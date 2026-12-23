"""对当前预览进行独立复核。重新查资料，逐项核对，未通过不交付可执行课表。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from racecoach.application.chat_context import ContextLimit
from racecoach.application.training_plan import purpose_matches, merge_sources
from racecoach.domain.plan_outline import InvalidOutline, source_events
from racecoach.domain.weekly_load import Text
from racecoach.storage.knowledge_search import MAX_HITS


class Finding(BaseModel):
    """一项复核结论，必须对应本次请求中的目标和依据。"""

    model_config = ConfigDict(strict=True, extra="forbid")
    target: Text
    source_check: Text
    transition_check: Text | None = None
    block_checks: list[Text] = Field(default_factory=list)
    reason: Text
    evidence_ids: list[Text] = Field(min_length=1)


class Review(BaseModel):
    """缺少依据与明确冲突分开处理。"""

    model_config = ConfigDict(strict=True, extra="forbid")
    status: Literal["pass", "revise", "insufficient"]
    checks_done: list[Finding]
    issues: list[Text]


def validate_review(reply, payload):
    """拒绝只给总体结论、冒用其他项目资料及遗漏实际课次的回复。"""
    try:
        result = Review.model_validate(reply)
    except ValidationError as exc:
        raise InvalidOutline.schema("复核须按约定返回 status、checks_done（每项含 target、source_check、reason、evidence_ids）和字符串列表 issues", exc) from None
    expected = {v["target"]: v for v in payload["checks"]}
    sources = {s["id"]: s for s in payload["sources"]}
    seen = set()
    for index, row in enumerate(result.checks_done):
        item = expected.get(row.target)
        refs = set(row.evidence_ids)
        if not item or row.target in seen or not refs <= sources.keys():
            raise InvalidOutline("复核对象或资料编号错误、重复")
        if not set(item["original_ids"]) <= refs or not refs.intersection(item["independent_ids"]):
            raise InvalidOutline.at("每项都须同时核对原引用和重新检索的资料", "checks_done", index, "evidence_ids")
        if any(not source_events(sources[key], item["events_m"]) for key in refs):
            raise InvalidOutline("复核资料与目标项目不符")
        # 每个练习按原顺序单独核对原例和个人调整，不能用整堂课的一句结论代替。
        blocks = item.get("data", {}).get("session", {}).get("blocks", [])
        if result.status == "pass" and len(row.block_checks) != len(blocks):
            raise InvalidOutline.at(f"{row.target} 的 block_checks 须按顺序逐个核对 {len(blocks)} 个练习",
                                    "checks_done", index, "block_checks")
        change = item.get("data", {}).get("goal", {}).get("changes", {})
        if result.status == "pass" and change.get("minimum_increase_m", 0) > 0 and not row.transition_check:
            raise InvalidOutline.at("本周下限超过上周上限。结合赛历、周间增量、近期参照和原文解释恢复条件与可行性",
                                    "checks_done", index, "transition_check")
        seen.add(row.target)
    if result.status == "pass":
        if seen != expected.keys() or result.issues:
            raise InvalidOutline("通过前须逐项复核且没有待解决问题")
    elif not result.issues:
        raise InvalidOutline("未通过时列明具体对象和原因")
    return result.model_dump()


def _items(extra):
    """逐周生成复核清单，保留目标、实际量与上一周的衔接。"""
    schedule = extra.get("schedule", {})
    allocated = {w["week"]: w for w in extra.get("load_allocation", {}).get("weeks", [])}
    previous = None
    for week in extra["weekly_load"]["weeks"]:
        number = week["week"]
        if week["evidence_ids"]:
            yield dict(target=f"W{number}", events_m=week["events_m"], refs=week["evidence_ids"],
                       terms=["周跑量", "训练负荷", "赛前减量" if week["competitions"] else "训练量递进",
                              week["objective"][:60]],
                       data=dict(goal=week, previous=previous,
                                 distance_plans=[dict(start=s["start"], estimate=s.get("distance_plan"),
                                                      total_m=s.get("planned_m")) for s in allocated.get(number, {}).get("segments", [])],
                                 actual=next((w for w in schedule.get("weeks", []) if w["week"] == number), None)))
        previous = {k: week[k] for k in ("week", "total_goal_m", "hard_days", "training_days")}
        allocation = allocated.get(number, {})
        for segment in allocation.get("segments", []):
            for i, goal in enumerate(segment["targets"], 1):
                yield dict(target=f"{segment['start']}-{i}", events_m=[goal["event_m"]], refs=goal["evidence_ids"],
                           terms=[goal["purpose"][:60], "训练量与强度", "恢复时间"],
                           data=dict(goal=goal, week=number, weekly_m=week["total_goal_m"],
                                     stages=week["stages"], history=week["history"],
                                     warnings=allocation["checks"]["review"]))
        for row in schedule.get("sessions", []):
            if row["week"] != number or row["kind"] != "training":
                continue
            terms = list(dict.fromkeys(b["purpose"][:60] for b in row["blocks"]))
            checks = [c for c in schedule["checks"] if c["start"] <= row["date"] <= c["end"]]
            yield dict(target=row["id"], events_m=sorted({b["event_m"] for b in row["blocks"]}), refs=row["evidence_ids"],
                       terms=terms[:4] + ["强度与恢复"], data=dict(session=row, checks=checks, stages=week["stages"],
                       assigned=[{key: t[key] for key in ("event_m", "purpose", "effort", "intensity_basis", "recovery")}
                                 for s in allocation.get("segments", []) for t in s["targets"] if row["date"] in t["dates"]]))


def review_plan(prompts, task, summary, extra, evidence, review_evidence, invoke):
    """同批共享原文，按实际引用数分批。复核资料独立核对权限，不重复调用生成流程。"""
    originals = {h["id"]: h for group in evidence for h in group}
    aliases = {s["id"]: s["chunk_id"] for section in ("weekly_load", "load_allocation", "schedule")
               for s in extra.get(section, {}).get("sources", [])}
    results = []
    schedule = extra.get("schedule", {})
    timeline = [{k: s[k] for k in ("id", "date", "kind", "purpose", "start", "duration_s", "high_intensity") if k in s}
                for s in schedule.get("sessions", [])]

    def review_batch(items):
        """超过单次资料或上下文容量时均分，单项仍过大则停止，绝不跳过。"""
        primary = [originals[key] for key in dict.fromkeys(k for i in items for k in i["original_ids"])]
        fresh = list({h["id"]: h for i in items for h in i["fresh"]}.values())
        if len({h["id"] for h in primary + fresh}) <= MAX_HITS:
            checks = [{k: v for k, v in i.items() if k != "fresh"} for i in items]
            dates = [i["data"]["session"]["date"] for i in items if "session" in i["data"]]
            nearby = []
            if dates:
                # 保留当前批次前后的安排，便于复核相邻刺激及跨周恢复。
                indices = [n for n, s in enumerate(timeline) if s["date"] in dates]
                nearby = timeline[max(0, min(indices)-7):max(indices)+8]
            data = dict(summary, checks=checks, plan=dict(history=summary["history_12w"], nearby=nearby,
                                                         references={k: v for k, v in aliases.items()
                                                                     if v in {h["id"] for h in primary}}))
            try:
                request = prompts.prepare("review", task=task, data=data, hits=primary, independent=fresh,
                                          todo={"goal": "独立核对每个目标及处方的个人依据、资料与适用条件"})
            except ContextLimit:
                pass
            else:
                review_evidence.append(primary + fresh)
                result = invoke(request, validate_review)
                results.extend(result["checks_done"])
                return result if result["status"] != "pass" else None
        if len(items) == 1:
            return dict(status="insufficient", issues=[items[0]["target"] + " 的必要资料超过复核容量"])
        mid = len(items) // 2
        return review_batch(items[:mid]) or review_batch(items[mid:])

    searches = {}
    def search(terms, events):
        """复核独立查证，只有本次复核内相同的词和项目复用查询结果。"""
        key = (tuple(terms), tuple(events))
        if key not in searches:
            searches[key] = prompts.search(terms, events, review=True)["data"]["hits"]
        return searches[key]

    batch = []
    for item in _items(extra):
        events = item["events_m"]
        hits = search(item.pop("terms"), events)
        item["original_ids"] = [aliases[key] for key in item.pop("refs")]
        # 复核按实际练习目的和项目筛选。不同来源只有在主题相关时才有优先权。
        data = item["data"]
        if "session" in data:
            groups = [purpose_matches(search, hits, b["purpose"], [b["event_m"]], kind=b.get("type")) for b in data["session"]["blocks"]]
            candidates = merge_sources(groups)
        elif "purpose" in data["goal"]:
            candidates = purpose_matches(search, hits, data["goal"]["purpose"], events,
                                         data["goal"].get("terms", []), data["goal"].get("kind"))
        else:
            candidates = [h for h in hits if source_events(h, events)]
        # 优先补入不同片段，只有相同原文时仍明确告知复核模型来源重合。
        candidates.sort(key=lambda h: h["id"] in item["original_ids"])
        if len(set(item["original_ids"])) >= MAX_HITS:
            candidates = [h for h in candidates if h["id"] in item["original_ids"]]
        if not candidates:
            return dict(status="insufficient", issues=[item["target"] + " 无可用复核资料"])
        item["fresh"] = candidates[:1]
        item["independent_ids"] = [h["id"] for h in item["fresh"]]
        batch.append(item)
        if len(batch) == 12:
            failure = review_batch(batch)
            if failure:
                return failure
            batch = []
    failure = review_batch(batch) if batch else None
    return failure or dict(status="pass", checks_done=results, issues=[])
