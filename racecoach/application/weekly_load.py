"""提纲与逐日排课之间的只读周规划，沿用原有检索权限、预算与重试。"""

from itertools import groupby
from statistics import median

from racecoach.domain.load_distribution import distribution
from racecoach.domain.plan_numbers import week_changes

from racecoach.application.plan_reconcile import reconcile_week
from racecoach.application.training_plan import merge_sources, select_sources
from racecoach.domain.plan_outline import InvalidOutline
from racecoach.domain.plan_capacity import capacity, ordinal
from racecoach.domain.weekly_load import checked_weekly, output_fields, source_checks, remaining_goal, purpose_loads

# 限制单次输出长度，不限定训练阶段或计划的周数。
BATCH_SIZE = 1


def _references(prompts, phase: dict, following: dict | None, *, strength=False) -> tuple[list[dict], dict]:
    """四类问题各自检索，再轮流取原文。命中主题只帮助定位，项目权限仍单独校验。"""
    events = phase["events_m"]
    objective = phase["objective"]
    ability = [(q["terms"], [q["event_m"]]) for q in phase["requests"] if q["event_m"] in events]
    questions = {
        "阶段总量": [([f"{event}米训练负荷", "周跑量", "训练量", objective[:60]], [event])
                     for event in events],
        "能力发展": ability + [([f"{event}米专项训练", "一般耐力", "专项耐力", "专项速度"], [event])
                               for event in events],
    }
    groups = {topic: select_sources(prompts, queries, phase=objective[:32])
              for topic, queries in questions.items()}
    # 递进原则可跨阶段使用。恢复和减量分开查，否则“赛前”过滤会排除赛后依据。
    groups["量强递进"] = select_sources(prompts, [
        (["负荷递增", "训练量与强度", "循序渐进", "调整周", "逐渐增加"], events)])
    recovery = [(["赛后恢复", "比赛后"], events), (["恢复时间", "阶段过渡", "恢复训练"], events)]
    if following:
        recovery.append(([following["objective"][:60]], events))
    if "赛前" in objective or "比赛" in objective:
        recovery.append((["赛前减量", "赛前训练"], events))
    groups["比赛恢复与转段"] = select_sources(prompts, recovery)
    # 整周要求力量日时，为力量单独查依据，避免跑步课例占满资料名额。
    if strength:
        groups["力量训练"] = select_sources(prompts, [
            (["力量训练", "基础力量", "爆发力", "力量耐力"], events),
            (["力量训练负荷", "力量训练恢复"], events)])
    hits = merge_sources(list(groups.values()))
    # prepare 按同一顺序分配 W 编号，一段原文可出现在多个检索结果中。
    ids = {h["id"]: f"W{i}" for i, h in enumerate(hits, 1)}
    topics = {name: [ids[h["id"]] for h in group if h["id"] in ids] for name, group in groups.items()}
    return hits, topics


def _running_reference(weeks: list[dict]) -> dict:
    """复用周报逐课去重后的距离，保留来源及覆盖率，未知距离不折算成零。"""
    rows = []
    for week in weeks:
        volume = week.get("running_volume")
        if volume:
            amount = volume["total"]
            meters = amount["known_range"][0] if amount["known_range"] else None
            known, total = amount["known"], amount["total"]
        else:
            # 兼容旧预览，用于回放；新请求只使用统一后的跑量。
            meters, known, total = week.get("estimated_running_m", [None, 0, 0])
        coros = week.get("estimated_from_coros", 0)
        if not known:
            basis = "未知"
        elif not coros:
            basis = "分段"
        else:
            basis = "高驰估算" if known == coros else "分段与高驰混合"
        rows.append(dict(start=week.get("start"), end=week.get("end"), meters=meters, basis=basis,
                         running_days=volume["running_days"] if volume else None,
                         training_days=week.get("days_recorded"), sessions=week.get("count"),
                         high=week.get("distribution", {}).get("known_high"),
                         unknown_intensity=week.get("distribution", {}).get("unknown_intensity"),
                         coros_load=week.get("coros_load"), srpe=week.get("srpe"),
                         known=known, total=total, coros_count=coros, complete=week.get("complete", False)))
    note = "只统计已知跑步记录。缺记录不能推断休息。"
    if any(row["coros_count"] for row in rows):
        note += "高驰距离可用于估计近期训练规模，可能包含热身、放松和恢复跑，不能当作正式工作距离或强度。"
    # 设备总量只能说明近期规模，不能与计划工作距离相除。训练天数另作可比参考。
    distances = [row["meters"] for row in rows if row["meters"] is not None and row["known"] == row["total"]]
    days = [w["days_recorded"] for w in weeks if w.get("days_recorded")]
    running_days = [row["running_days"] for row in rows if row["training_days"] and row["running_days"] is not None]
    return dict(weeks=rows, note=note, running_days_median=median(running_days) if running_days else None,
                observed_median_m=median(distances) if distances else None,
                minimum_m=min(distances, default=None), maximum_m=max(distances, default=None),
                known_weeks=len(distances),
                recorded_days_median=median(days) if days else None)


def _weekly_validator(reference: dict, check=checked_weekly):
    """有设备跑量却首次报缺项时，借用原有的一次纠错机会复核，保留真实缺口。"""
    first = True

    def validate(reply: dict, payload: dict) -> dict:
        """格式错误也消耗一次机会，第二次仍无依据时按资料不足返回。"""
        nonlocal first
        reconsider = first and any(row["coros_count"] for row in reference["weeks"])
        first = False
        result = check(reply, payload)
        if reconsider and result["status"] == "insufficient":
            raise InvalidOutline("请复核缺项。已有高驰估算距离，可参考近期规模。无需补录，"
                                 "按原文支持的单位规划。若仍缺关键训练或恢复依据，保留 insufficient。")
        return result

    return validate


def _missing(gaps: list[str], reference: dict) -> dict:
    """避免把未完成的周目标误用为完整计划。"""
    return {"status": "insufficient", "weeks": [], "sources": [], "gaps": gaps, "running_reference": reference}


def _audit_weeks(weeks: list, task: dict, reference: dict) -> None:
    """按实际日期重算训练分布。保留比赛和跨周连续日，未定量的训练列为待核实。"""
    previous, last_pattern = [], None
    races = {e["local_date"] for e in task.get("entries", []) if "local_date" in e}
    for week in weeks:
        targets = [t for s in week["segments"] for t in s["targets"]]
        dates = set(week["training_days"]) | {d for d in races if week["start"] <= d <= week["end"]}
        limits, flags = source_checks(targets)
        # 仅标记重复的目的、强度与频率，不把重复自动判为不合理。
        pattern = sorted((t["event_m"], t["purpose"], t["effort"], len(t["dates"])) for t in targets)
        if pattern and pattern == last_pattern:
            flags.append("训练目的、预计强度和频率与上周相同，需确认维持或递进依据")
        last_pattern = pattern
        records = []
        for day in sorted(dates):
            today = [t for t in targets if day in t["dates"]]
            hard = day in races or any(t["effort"] == "hard" for t in today)
            # 一天多个目的可能属于同一堂课。这里只比较日期，不伪造训练开始时间。
            records.append(dict(id=day, local_date=day, starts_at=None, ends_at=None, high=hard,
                                legs=False, repeated=False))
        stats = distribution(records, previous)
        previous.extend(records)
        if stats["max_consecutive_days"] >= 7:
            flags.append("连续至少七天有训练或比赛，需核对恢复")
        if any(t["kind"] == "run" for t in targets) and week["running_m"] is None:
            flags.append("工作距离未确定，不能据此确认增量或减量")
        for t in targets:
            if t.get("estimate"):
                flags.append(t["purpose"] + "：" + t["estimate"]["review"])
        if any(t["unit"] in ("sessions", "qualitative") for t in targets):
            flags.append("仍有目标未量化，排课时须另查剂量依据")
        if stats["high_sessions"] and not any(t["kind"] == "run" and t["effort"] == "easy" for t in targets):
            flags.append("本周有比赛或重点课，未单列轻松跑")
        if week.get("known_work_m") and week.get("total_goal_m"):
            if week["known_work_m"][1] > week["total_goal_m"]["maximum"]:
                flags.append("不能同时选用所有工作距离上限，排课时须为热身、慢跑恢复和放松留出里程")
        week["checks"] = dict(source_limits=limits, high_days=stats["high_sessions"], longest_streak=stats["max_consecutive_days"],
                              recorded_days_median=reference["recorded_days_median"], review=flags)


def _brief_targets(targets: list[dict]) -> list[dict]:
    """后续分配只需要已用日期、目的和规模，避免重复发送原文、个人历史和旧批次编号。"""
    fields = ("event_m", "kind", "purpose", "dates", "unit", "minimum", "maximum", "effort", "recovery")
    return [{k: t[k] for k in fields if k in t} for t in targets]


def _hard_dates(calendar, task, overview):
    """从最后一周倒推可选重点日，避免本周末占用下一周唯一可行重点日的前一天。"""
    races = {ordinal(e["local_date"]) for e in task.get("entries", [])}
    candidates = {}
    for _, batch in calendar:
        candidates.setdefault(batch["week"], []).extend(batch["slots"])
    following = None
    allowed = {}
    for number in sorted(candidates, reverse=True):
        days = [d for d in candidates[number] if (following is None or ordinal(d) < following - 1)
                and all(abs(ordinal(d) - race) > 1 for race in races)]
        allowed[number] = sorted(days)
        needed = overview[number]["hard_days"]
        if needed:
            # 日期取负后用同一个间隔算法从晚到早选择。只保留可行边界，不替模型指定日期。
            latest = capacity({-ordinal(d) for d in days}, set())
            if len(latest) < needed:
                raise InvalidOutline(f"第{number}周缺少可用重点日，请复查整周目标")
            following = -latest[needed - 1]
    return allowed


def build_weekly(prompts, task: dict, summary: dict, calendar: list, evidence: list, invoke) -> dict:
    """按阶段检索，每批一周内的一个阶段。遇到周中转段，扣除前一阶段已占用的日期。"""
    reference = _running_reference(summary.get("weeks", []))
    overview = {w["week"]: w for w in summary.get("overall_goals", [])}
    hard_dates = _hard_dates(calendar, task, overview) if overview else {}
    revised = False
    phases = [phase for phase, _ in calendar]
    following = {a["id"]: b for a, b in zip(phases, phases[1:]) if a["id"] != b["id"]}
    limit = task["availability"].get("max_days") or 7
    segments, sources, used = [], [], {}
    for phase, group in groupby(calendar, key=lambda pair: pair[0]):
        batches = [batch for _, batch in group]
        next_phase = following.get(phase["id"])
        hits = []
        for offset in range(0, len(batches), BATCH_SIZE):
            windows, fixed = [], {}
            for batch in batches[offset:offset+BATCH_SIZE]:
                goal = overview.get(batch["week"], {})
                remaining = goal.get("training_days", limit) - len(used.get(batch["week"], set()))
                if batch["slots"] and remaining:
                    windows.append(dict(batch, remaining_days=remaining, allowed_dates=list(batch["slots"])))
                else:
                    fixed[batch["start"]] = dict(week=batch["week"], start=batch["start"], end=batch["end"],
                        targets=[], progression="保留已确定的日历安排",
                        rest_reason="本周可训练天数已用完" if remaining == 0 else "仅比赛、占位或不可练日")
            if windows:
                if not hits:
                    strength = any(overview.get(b["week"], {}).get("strength_days") for b in batches)
                    hits, topics = _references(prompts, phase, next_phase, strength=strength)
                    if not hits:
                        return _missing([f"{phase['id']} 缺少适用的阶段负荷和恢复依据"], reference)
                    evidence.append(hits)
                previous = [dict(week=s["week"], phase_id=s["phase_id"], targets=_brief_targets(s["targets"]))
                            for s in segments[-2:]]
                data = dict(summary, phase=phase, windows=windows, previous_targets=previous,
                            source_topics=topics, running_reference=reference, output_fields=output_fields(),
                            next_objective=next_phase["objective"] if next_phase else None)
                if overview:
                    # 整周范围只读，分配阶段的输出清单也不再要求模型填写。
                    data["output_fields"].pop("total_goal_m")
                    target_fields = data["output_fields"]["targets[]"]
                    target_fields.remove("dose_days?")
                    target_fields.extend(["per_day_min_m?", "per_day_max_m?"])
                    data["output_fields"]["weeks[]"] = ["progression", "targets", "distance_plan?", "rest_reason?"]
                    data["overall_goals"] = []
                    for window in windows:
                        number = window["week"]
                        # 让模型在分配训练量前看到跨周变化，保留原始周目标供回退使用。
                        goal = dict(overview[number])
                        pair = [dict(overview[number-1]), goal] if number-1 in overview else [goal]
                        week_changes(pair, reference["observed_median_m"])
                        prior = [t for s in segments if s["week"] == number for t in s["targets"]]
                        later = sum(len(b["slots"]) for _, b in calendar
                                    if b["week"] == number and b["start"] > window["end"])
                        window["hard_dates"] = [d for d in hard_dates[number] if d in window["slots"]]
                        window["later_hard_dates"] = [d for d in hard_dates[number] if d > window["end"]]
                        # 同周前段只扣一次，下一阶段沿用同一周目标，不能重新申领整周跑量。
                        prior_m = [sum(s.get("planned_m", [0, 0])[i] for s in segments if s["week"] == number)
                                   for i in (0, 1)]
                        data["overall_goals"].append(dict(goal, prior_m=prior_m, prior=_brief_targets(prior), later_days=later,
                                                          remaining=remaining_goal(goal, prior)))
                # 把这次真正能安排的天数列在任务旁，避免模型把赛历或上一批天数再算一遍。
                counts = [(g["week"], g["remaining"], g["later_days"]) for g in data.get("overall_goals", [])]
                request = prompts.prepare("weekly_load", task=task, data=data, hits=hits,
                                          todo={"goal": "按整周目标与原文分配本段训练目的。非空训练段省略rest_reason。按日期去重满足[周次,剩余各类天数,留给后段的可用日数]。",
                                                "day_counts": counts,
                                                "allowed_events_m": phase["events_m"],
                                                "dates_by_start": {w["start"]: w["allowed_dates"] for w in windows}})
                result = invoke(request, _weekly_validator(reference))
                if "conflict" in result:
                    result = reconcile_week(result, request[1], prompts, overview, summary.get("goal_sources", []),
                                            evidence, calendar, invoke)
                    if "revision" in result:
                        # 只替换本地映射。后段失败时，调用者仍持有完整的原周目标。
                        overview[windows[0]["week"]] = result.pop("revision")
                        hard_dates = _hard_dates(calendar, task, overview)
                        revised = True
                if result["gaps"]:
                    return _missing([f"{phase['id']} {windows[0]['start']} 起：{gap}" for gap in result["gaps"]], reference)
                # 本阶段重复调用共用同一批原文，跨阶段使用独立编号。
                prefix = phase["id"] + "-"
                for item in result["weeks"]:
                    if "total_goal_m" in item:
                        goal = item["total_goal_m"]
                        goal["evidence_ids"] = [prefix + ref for ref in goal["evidence_ids"]]
                    for target in item["targets"]:
                        target["evidence_ids"] = [prefix + ref for ref in target["evidence_ids"]]
                    if "running_m" in item:
                        mileage = item["running_m"]
                        mileage["evidence_ids"] = [prefix + ref for ref in mileage["evidence_ids"]]
                    fixed[item["start"]] = item
                if not sources or sources[-1]["phase_id"] != phase["id"]:
                    for ref, hit in zip(request[1]["sources"], hits, strict=True):
                        sources.append(dict(id=prefix + ref["id"], phase_id=phase["id"], chunk_id=hit["id"],
                                            title=ref["title"], locator=ref["locator"],
                                            document_version=hit["document_version"], content_hash=hit["content_hash"]))
            for item in sorted(fixed.values(), key=lambda x: x["start"]):
                segments.append(dict(item, phase_id=phase["id"]))
                used.setdefault(item["week"], set()).update(day for t in item["targets"] for day in t["dates"])
    weeks = []
    for number, parts in groupby(segments, key=lambda s: s["week"]):
        items = list(parts)
        # 只在所有跑步段都有依据时提供整周合计，缺失不按零米处理。
        runs = [s for s in items if any(t["kind"] == "run" for t in s["targets"])]
        total = None
        if runs and all("running_m" in s for s in runs):
            total = {k: sum(s["running_m"][k] for s in runs) for k in ("minimum", "maximum")}
        # 整周目标始终沿用上一步的结果。仅旧版回放需要合计各段的目标。
        goal = None
        if number in overview:
            goal = overview[number]["total_goal_m"]
        elif runs and all("total_goal_m" in s for s in runs):
            goal = {k: sum(s["total_goal_m"][k] for s in runs) for k in ("minimum", "maximum")}
        weeks.append(dict(total_goal_m=goal, week=number, start=items[0]["start"], end=items[-1]["end"], running_m=total,
                          training_days=sorted(used[number]), segments=items, **purpose_loads(items)))
    _audit_weeks(weeks, task, reference)
    for week in weeks:
        goal = overview.get(week["week"], {})
        if goal:
            targets = [t for s in week["segments"] for t in s["targets"]]
            if any(remaining_goal(goal, targets).values()):
                return _missing([f"第{week['week']}周合并后各类训练日未达到周目标"], reference)
            if goal["total_goal_m"]:
                week["planned_m"] = [sum(s.get("planned_m", [0, 0])[i] for s in week["segments"]) for i in (0, 1)]
    return {**({"revised_weeks": list(overview.values())} if revised else {}), "status": "draft", "weeks": weeks, "sources": sources, "gaps": [],
            "running_reference": reference}
