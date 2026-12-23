"""先按完整计划周确定整体负荷，再按需进入目的分配。整周阶段不发送课例候选或每日可用时段。"""

from itertools import groupby

from racecoach.application.training_plan import select_sources
from racecoach.application.weekly_load import _running_reference, _missing, _weekly_validator
from racecoach.domain.plan_capacity import capacity, ordinal
from racecoach.domain.weekly_overview import validate_overview


def _windows(calendar, task):
    """合并跨阶段周，训练上限全周只算一次。日历仅在本机用于验算。"""
    races = {ordinal(e["local_date"]) for e in task["entries"]}
    limit = task["availability"].get("max_days") or 7
    windows, calendars = [], {}
    for number, group in groupby(calendar, key=lambda pair: pair[1]["week"]):
        parts = list(group)
        days = {ordinal(day) for _, batch in parts for day in batch["slots"]}
        calendars[number] = days
        stages = [dict(id=p["id"], start=b["start"], end=b["end"], objective=p["objective"],
                       load_strategy=p["load_strategy"], events_m=p["events_m"]) for p, b in parts]
        events = sorted({event for p, _ in parts for event in p["events_m"]})
        fixed = [item for _, b in parts for item in b["fixed"] if item["kind"] in ("race", "reserved")]
        windows.append(dict(week=number, start=stages[0]["start"], end=stages[-1]["end"],
                            stages=stages, events_m=events, competitions=fixed,
                            max_days=min(limit, len(days)), max_hard_days=min(limit, len(capacity(days, races)))))
    return windows, calendars


def _load_sources(prompts, window):
    """分别检索规模、递进、恢复、比赛安排。跨阶段保留各阶段依据，暂不按具体动作检索。"""
    events = window["events_m"]
    queries = [([f"{event}米训练负荷", "周跑量", "训练量与强度"], [event]) for event in events]
    queries.extend([(["负荷递增", "循序渐进", "调整周"], events),
                    (["重点训练", "恢复时间", "训练频率"], events),
                    (["一般耐力", "有氧持续跑", "轻松跑与专项训练安排"], events)])
    if window["competitions"] or any("赛" in p["objective"] for p in window["stages"]):
        queries.extend([(["赛前减量", "比赛周"], events), (["赛后恢复", "阶段过渡"], events)])
    queries.extend(([p["objective"][:60], p["load_strategy"][:60]], p["events_m"]) for p in window["stages"])
    return select_sources(prompts, queries)


def build_overview(prompts, task, summary, calendar, evidence, invoke):
    """同阶段每批最多四周。前批已通过的目标只作衔接，失败不返回半份计划。"""
    windows, calendars = _windows(calendar, task)
    reference = _running_reference(summary["weeks"])
    goals, sources, last = [], [], None
    # 比赛周和普通周分开检索，防止同一阶段的比赛条件被忽略。
    def scope(w):
        """只在阶段组合与有无比赛均相同时共用资料。"""
        return tuple(p["id"] for p in w["stages"]), bool(w["competitions"])

    for _, group in groupby(windows, key=scope):
        items = list(group)
        active = [w for w in items if w["max_days"]]
        hits = _load_sources(prompts, active[0]) if active else []
        if active and not hits:
            return _missing([f"第{active[0]['week']}周缺少可用负荷依据"], reference)
        if hits:
            evidence.append(hits)
        for index in range(0, len(items), 4):
            batch = items[index:index+4]
            pending = [w for w in batch if w["max_days"]]
            confirmed = {}
            if pending:
                data = dict(summary, windows=pending, previous_goals=goals[-2:], running_reference=reference)
                request = prompts.prepare("weekly_overview", task=task, data=data, hits=hits,
                                          todo={"goal": "确定整周训练规模、频率、强度分布与恢复，不分配具体课程"})

                def validate(reply, payload):
                    """校验通过前不修改跨周状态，重试从同一个起点开始。"""
                    result, final_day = validate_overview(reply, payload, calendars, last)
                    return dict(result, last=final_day)

                result = invoke(request, _weekly_validator(reference, validate))
                last = result["last"]
                if result["gaps"]:
                    return _missing([f"第{pending[0]['week']}周起：{g}" for g in result["gaps"]], reference)
                prefix = f"week{pending[0]['week']}-"
                for source, hit in zip(request[1]["sources"], hits, strict=True):
                    sources.append(dict(id=prefix + source["id"], title=source["title"], locator=source["locator"],
                                        chunk_id=hit["id"], document_version=hit["document_version"],
                                        content_hash=hit["content_hash"]))
                for goal in result["weeks"]:
                    goal["evidence_ids"] = [prefix + ref for ref in goal["evidence_ids"]]
                    confirmed[goal["week"]] = goal
            for w in batch:
                goal = confirmed.get(w["week"])
                if not w["max_days"]:
                    goal = dict(training_days=0, running_days=0, hard_days=0, strength_days=0,
                                total_goal_m=None, history_start=None, history=None, objective="仅保留固定赛历或休息", progression="没有可训练日",
                                recovery="不追加训练", uncertainty="比赛负荷另计", evidence_ids=[])
                goals.append({**w, **goal})
    return dict(status="draft", weeks=goals, sources=sources, running_reference=reference, gaps=[])
