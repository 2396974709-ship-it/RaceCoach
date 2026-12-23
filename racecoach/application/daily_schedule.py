"""从已核对的提纲按阶段、计划周生成每日草稿。此处不写数据库、不启用课表。"""

from datetime import date, timedelta
from zoneinfo import ZoneInfo

from racecoach.domain.daily_fields import prefix_sources
from racecoach.application.chat_context import ContextLimit
from racecoach.application.training_plan import source_events, PlanPrompts, select_sources, merge_sources, purpose_matches
from racecoach.domain.intake import CATALOG
from racecoach.domain.plan_outline import InvalidOutline
from racecoach.domain.schedule_targets import check_targets, week_budget
from racecoach.domain.plan_schedule import calendar_batches, checked_batch
from racecoach.storage.sync_jobs import now_utc
from racecoach.storage.knowledge_search import MAX_HITS


def _references(prompts: PlanPrompts, phase: dict, target: dict) -> list[dict]:
    """按目的和项目分别检索。主资料与补充资料分开授权，避免恢复原则被用作主课例。"""
    groups = []
    for goal in target["targets"]:
        events = goal.get("events_m") or [goal["event_m"]]
        purpose = goal["purpose"][:60]
        # 先查阶段内原文，同时查不带阶段的训练方法。阶段说明不能挤掉通用课例。
        terms = list(dict.fromkeys([purpose, *goal["terms"]]))[:5]
        scoped = select_sources(prompts, [(terms, events)], phase=phase["objective"][:32])
        # 第一轮放不下的第五条放在前面。两轮合计保留模型的所有搜法。
        methods = [purpose, *goal["terms"][4:], purpose + "训练方法"]
        methods.extend(word for term in goal["terms"] for word in term.split())
        methods.extend(goal["terms"])
        details = select_sources(prompts, [(list(dict.fromkeys(methods))[:5], events)])
        def search(words, projects):
            """单独检索本次目的，沿用排课原文授权。"""
            return select_sources(prompts, [(words, projects)])

        hits = purpose_matches(search, scoped + details, purpose, events, goal["terms"], goal.get("kind"))
        if "events_m" in goal:
            # 兼项目的优先覆盖全部项目。图注、媒体署名不能作为排课依据。
            # 仅排除纯署名行，不因一行署名丢弃同段训练正文。
            hits = [h for h in hits if any(line.strip() and not line.strip().startswith("图片来源")
                                           for line in h["excerpt"].splitlines())]
            # 复合目的常先命中阶段名。用实际训练方法补查，先保留包含方法原文的段落。
            methods = [word for word in ("持续跑", "轻松跑", "一般耐力", "间歇跑", "重复跑", "力量", "技术", "体能")
                       if any(word in term for term in terms)]
            if "一般耐力" in methods or "恢复性有氧" in purpose:
                methods = list(dict.fromkeys(["持续跑", "轻松跑", *methods]))
            if methods:
                extra_hits = search(methods[:5], events)
                matched = [h for h in extra_hits if any(word in h["excerpt"] for word in methods)
                           and source_events(h, events)]
                hits = merge_sources([matched, hits])
            hits.sort(key=lambda h: -len(set(source_events(h, events)) & set(events)))
        groups.append(hits)
    extra = select_sources(prompts, [(["训练负荷", "恢复", "轻松跑"], phase["events_m"])],
                           phase=phase["objective"][:32])
    # 先覆盖每个目的，再给各目的补候选。补充资料可以解释恢复，但不能替代缺失的主依据。
    hits = merge_sources([*groups, extra], limit=max(MAX_HITS, 2 * len(groups) + len(extra)))
    ids = {hit["id"]: f"D{i}" for i, hit in enumerate(hits, 1)}
    for goal, group in zip(target["targets"], groups, strict=True):
        goal["source_ids"] = [ids[h["id"]] for h in group if h["id"] in ids]
        if "events_m" in goal:
            goal["support_ids"] = [ids[h["id"]] for h in extra
                                   if h["id"] in ids and source_events(h, goal["events_m"])]
    return hits


def _request(prompts, context, data, hits, topics):
    """容量不足时只移除末尾补充资料，保持每个目标至少一个候选及原编号。"""
    goals = data["weekly_target"]["targets"]
    while True:
        try:
            request = prompts.prepare("schedule", task=context, todo={"goal": "按各目的和剩余周目标安排本批训练"},
                                      data=data, hits=hits, topics=tuple(topics))
            return request, hits
        except ContextLimit:
            last = f"D{len(hits)}"
            if len(hits) <= 1 or any(t["source_ids"] == [last] for t in goals):
                raise ContextLimit("context_limit", help_text="本批必要课例与训练目标超过上下文容量，未生成课表。") from None
            hits = hits[:-1]
            for goal in goals:
                goal["source_ids"] = [ref for ref in goal["source_ids"] if ref != last]


def _neighbors(sessions: list[dict], phase: dict | None) -> dict:
    """传递过去七个日历日的实际草稿及下一阶段方向，不传旧批次引用编号。"""
    previous = []
    if sessions:
        cutoff = date.fromisoformat(sessions[-1]["date"]) - timedelta(days=6)
        for item in reversed(sessions):
            if item["date"] < cutoff.isoformat():
                break
            brief = {k: v for k, v in item.items() if k not in ("reason", "evidence_ids", "warmup", "cooldown")}
            if "blocks" in brief:
                brief["blocks"] = [{k: v for k, v in b.items() if k not in ("source_id", "support_ids", "goal_id")}
                                   for b in brief["blocks"]]
            previous.append(brief)
    return {"previous": previous[::-1], "next_objective": phase["objective"] if phase else None}


def _missing(gaps: list[str]) -> dict:
    """明确区分材料不足与计划完成，不将半份课表作为可用草稿交付。"""
    return {"status": "insufficient", "gaps": gaps, "sessions": [], "sources": []}


def _validate(reply: dict, payload: dict) -> dict:
    """仅接收完整草稿或附具体原因的缺口报告，非法结果由共用调用器限次纠正。"""
    gaps = reply.get("gaps")
    # 自报关键缺口时停止，不引导模型删掉警告来取得通过。
    if reply.get("status") in ("draft", "insufficient") and isinstance(gaps, list) and gaps:
        if all(isinstance(g, str) and g.strip() for g in gaps):
            return _missing(gaps)
    if reply.get("status") != "draft" or gaps != []:
        raise InvalidOutline("草稿的 gaps 必须为空，有缺项时返回 insufficient 并列明原因")
    sessions = checked_batch(reply, payload)
    expected = set(payload["batch"]["slots"])
    if {s["date"] for s in sessions if s["kind"] == "training"} != expected:
        raise InvalidOutline("训练日与周目标不符，依据不足请明确报告缺项")
    sources = {s["id"]: s["excerpt"] for s in payload["sources"]}
    target = payload["weekly_target"]
    try:
        checks = check_targets(sessions, target, sources)
    except InvalidOutline as exc:
        if not exc.fields:
            raise
        # checked_batch 已按时间排序。通过已校验唯一的日期、开始时间找回原稿序号。
        positions = {(r["date"], r["start"]): i for i, r in enumerate(reply["sessions"])}
        fields = {}
        for (_, index, *tail), hint in exc.fields.items():
            row = sessions[index]
            fields[("sessions", positions[row["date"], row["start"]], *tail)] = hint
        raise InvalidOutline(str(exc), fields=fields) from exc
    # 已量化的目标必须能完整复算，不能只检查已知部分或只满足范围的一端。
    pending = [c["goal_id"] for c in checks["purposes"] if c["status"] in ("partial", "unknown")]
    if pending or checks["total_status"] in ("partial", "unknown"):
        details = [f"{c['goal_id']} 实算{c['actual']}，要求{c['expected']} {c['unit']}"
                   for c in checks["purposes"] if c["goal_id"] in pending]
        if checks["total_status"] in ("partial", "unknown"):
            details.append(f"周累计已知{checks['cumulative_known_m']}米，要求{target['whole_week_m']}")
        raise InvalidOutline("无法核实完整范围：" + "；".join(details) + "。不可缩窄估计凑数，缺依据时返回缺项。")
    return {"sessions": sessions, "gaps": [], "checks": checks}


def plan_calendar(task: dict, phases: list) -> tuple:
    """周目标和每日排课共用同一当地时刻及日历，避免跨阶段日期错位。"""
    now = now_utc().astimezone(ZoneInfo(task["timezone"]))
    return now, list(calendar_batches(task, phases, now))


def build_schedule(prompts: PlanPrompts, task: dict, plan: dict, summary: dict, evidence: list, invoke,
                   calendar: list, now, weekly: dict) -> dict:
    """各批共用提纲的版本核验、模型预算和重试机制。只有全部日期完成才返回草稿。"""
    phases = plan["phases"]
    following = {a["id"]: b for a, b in zip(phases, phases[1:])}
    sessions, sources, checks = [], [], []
    context = dict(task, exercises=CATALOG["exercises"], sprint_purposes=CATALOG["sprint_purposes"])
    # 分段排课共用整周范围，不能让每个阶段各自完成一整周的总量。
    weeks = {w["week"]: w for w in weekly["weeks"]}
    targets = {s["start"]: s for w in weeks.values() for s in w["segments"]}
    for number, (phase, window) in enumerate(calendar, 1):
        current_phase, week = phase["id"], window["week"]
        segment = targets[window["start"]]
        # 只给排课副本加编号，避免改写已经通过的目的分配。
        target = dict(segment, whole_week_m=weeks[week].get("total_goal_m"),
                      targets=[dict(t, goal_id=f"B{number}-T{i}") for i, t in enumerate(segment["targets"], 1)])
        days = {d for t in target["targets"] for d in t["dates"]}
        batch = dict(window, slots={d: v for d, v in window["slots"].items() if d in days},
                     remaining_days=len(days))
        rows = list(batch["fixed"])
        # 只有周目标明确留空的可用日期才作为休息日，不能覆盖正式比赛。
        rows.extend({"date": d, "kind": "rest", "reason": target.get("rest_reason") or "按周目标留出恢复时间"}
                    for d in window["slots"] if d not in days)
        if days:
            hits = _references(prompts, phase, target)
            missing = [f"{t['event_m']}米 {t['purpose']}" for t in target["targets"] if not t["source_ids"]]
            if missing:
                return _missing([f"{batch['start']} 缺少课例依据：" + "、".join(missing)])
            target["budget"] = week_budget(weeks[week], segment, sessions)
            # 明示每天涉及的目标和各目的总额度，避免把周目标重复安排到每一天。
            target["by_date"] = {day: [t["goal_id"] for t in target["targets"] if day in t["dates"]]
                                 for day in sorted(days)}
            data = dict(summary, phase=phase, batch=batch, weekly_target=target,
                        neighbors=_neighbors(sessions, following.get(current_phase)))
            topics = ["training-load"]
            if batch["fixed"] and any("entry_id" in row for row in rows):
                topics.append("competition")
            if any(t["kind"] == "strength" for t in target["targets"]):
                topics.append("strength")
            request, hits = _request(prompts, context, data, hits, topics)
            evidence.append(hits)
            result = invoke(request, _validate)
            if result["gaps"]:
                return _missing([f"{batch['start']} 至 {batch['end']}：{gap}" for gap in result["gaps"]])
            # D1 等编号只在当前模型请求有效。合并前加批号，避免后续批次误用同名来源。
            checks.append(result["checks"])
            used = set()
            for item in result["sessions"]:
                if item["kind"] == "training":
                    used.update(item["evidence_ids"])
                    for block in item["blocks"]:
                        prefix_sources(block, f"B{number}-")
                    item["evidence_ids"] = [f"B{number}-{key}" for key in item["evidence_ids"]]
                rows.append(item)
            # 核验原文按检索顺序返回。保留本地片段编号与版本，便于后续独立复核。
            for ref, hit in zip(request[1]["sources"], hits, strict=True):
                if ref["id"] in used:
                    sources.append({"id": f"B{number}-{ref['id']}", "chunk_id": hit["id"],
                                    "document_version": hit["document_version"], "content_hash": hit["content_hash"],
                                    "title": ref["title"], "locator": ref["locator"]})
        # 同日比赛沿用赛历顺序，训练课在校验时已按当地时刻排序。
        for row in sorted(rows, key=lambda r: r["date"]):
            sessions.append(dict(row, id=f"S{len(sessions)+1}", phase_id=current_phase, week=week))
    check_start(now, sessions)
    return {"status": "draft", "sessions": sessions, "sources": sources, "gaps": [], "checks": checks}


def check_start(now, sessions):
    """模型请求可能持续数分钟，交付前再次确认首课没有过期。"""
    # 在生成后再次检查首日。排课可能花几分钟，避免交付已经错过的开练时间。
    finished = now_utc().astimezone(now.tzinfo)
    if finished.date() != now.date() or any(
        row["kind"] == "training" and row["date"] == finished.date().isoformat()
        and row["start"] <= finished.strftime("%H:%M") for row in sessions
    ):
        raise InvalidOutline("生成期间已跨日或首堂训练时间已过，请重新生成。")
