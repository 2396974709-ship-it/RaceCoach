"""按整周核验逐日草稿。可执行性错误阻止交付，预估差异仅记录供专业复核。"""

from racecoach.domain.daily_fields import block_sources, allowed_support, check_links
from racecoach.domain.plan_facts import administrative, contradiction
from racecoach.domain.plan_outline import InvalidOutline
from racecoach.domain.plan_schedule import DayConflict, checked_batch
from racecoach.domain.running_volume import distance_sum, planned_volume, volume_status, work_status
from racecoach.domain.schedule_targets import _check_session


def validate_daily(reply, payload, *, pace=None):
    """校验一个计划周。固定日期由本机补，模型只能填写可用日期。"""
    gaps = reply.get("gaps")
    if not isinstance(gaps, list) or any(not isinstance(g, str) or not g.strip() for g in gaps):
        raise InvalidOutline("gaps 应为非空说明组成的数组")
    if reply.get("status") == "insufficient" and gaps:
        return dict(status="insufficient", gaps=gaps)
    if reply.get("status") != "draft":
        raise InvalidOutline("请返回完整草稿或说明缺少的依据")
    week = payload["week_goal"]
    formal = week.get("work_only", False)
    sources = {s["id"]: s["excerpt"] for s in payload["sources"]}
    allowed = {str(e): [s["id"] for s in payload["sources"] if e in s["allowed_events_m"]]
               for e in payload["phase"]["events_m"]}
    errors = {}
    rows = checked_batch(reply, dict(payload, citations_by_event=allowed, automatic_pace=pace is not None),
                         issues=errors)
    # 原稿检查不依赖整堂课解析成功。即使某一趟缺字段，也能同时检查场地、引用和重点标记。
    try:
        check_links(reply, payload)
    except InvalidOutline as exc:
        # 练习来源错误由工作段修正，整课清单由程序重建，不能让模型同时改两份编号。
        for path in exc.fields:
            if path[2:3] == ("blocks",) and path[-1] in ("source_id", "support_ids"):
                errors.pop((*path[:2], "evidence_ids"), None)
        errors.update(exc.fields)
    positions = {}
    for i, raw in enumerate(reply["sessions"]):
        if not isinstance(raw, dict) or not isinstance(raw.get("date"), str):
            continue
        if raw.get("start") is None or isinstance(raw["start"], str):
            positions[raw["date"], raw.get("start")] = i
        if raw.get("kind") == "training":
            if raw.get("high_intensity") is None:
                errors["sessions", i, "high_intensity"] = "说明是否为重点强度课"
            venues = payload["task"]["availability"]["venues"]
            if raw.get("venue") not in venues:
                errors["sessions", i, "venue"] = f"{raw['date']} 场地不可用，可选 {venues}"
    goals = {g["id"]: g for g in week["purposes"]}
    amounts = {key: {} for key in goals}
    flags, runs, daily = [], [], {}
    trained, hard = set(), set()
    races = [*payload["task"].get("nearby_races", []),
             *(dict(id=r.get("entry_id"), local_date=r["date"], event_m=r["event_m"])
               for r in payload["batch"].get("fixed", []) if r.get("kind") in ("race", "reserved"))]
    for row in rows:
        pos = positions[row["date"], row.get("start")]
        for field in ("purpose", "reason"):
            if error := contradiction(row.get(field), races):
                errors["sessions", pos, field] = error
        if row["kind"] != "training":
            continue
        day = row["date"]
        if administrative(row["purpose"]):
            errors["sessions", pos, "purpose"] = "请按实际练习填写训练目的，监测或补记只能作说明"
        stages = [p for p in payload["phase"]["stages"] if p["start"] <= day <= p["end"]]
        if len(stages) != 1:
            raise InvalidOutline(f"{day} 无法对应唯一训练阶段，请核对日历")
        stage = stages[0]
        trained.add(day)
        if row.get("high_intensity"):
            hard.add(day)
        # 同一周目的可服务多个项目，但每个工作段只能按实际服务的项目计一次量。
        assigned = {}
        complete = True
        # 同一目的有多个项目时以整课主项目为锚点，避免让模型改动已经匹配的工作段。
        ordered = sorted(enumerate(row["blocks"]),
                         key=lambda pair: pair[1].get("event_m", row["event_m"]) != row["event_m"])
        for i, block in ordered:
            path = ("sessions", pos, "blocks", i)
            key = block.get("goal_id")
            goal = goals.get(key)
            event = block.setdefault("event_m", row["event_m"])
            if not block.get("evidence"):
                errors.setdefault(path + ("evidence",), "缺少原文含义与个人适用理由")
                complete = False
            if not goal:
                errors[path + ("goal_id",)] = "请选择本周目的编号，新增目的请在 gaps 提议"
                complete = False
                continue
            if event not in goal["events_m"] or event not in stage["events_m"]:
                errors[path + ("event_m",)] = "项目不属于当天阶段或该周目的"
                complete = False
                continue
            if key in assigned and assigned[key]["event_m"] != event:
                errors[path + ("event_m",)] = f"本课同一目的应使用同一项目 {assigned[key]['event_m']} 米"
                complete = False
                continue
            # 引用错误已按原稿编号登记，换原文后由程序重建整课清单。
            support = allowed_support(goal).intersection(allowed[str(event)], row["evidence_ids"])
            if block.get("source_id") not in goal["source_ids"] or not set(block_sources(block)) <= support:
                if not any(p[:2] == ("sessions", pos) for p in errors):
                    errors[path + ("source_id",)] = "请选择本目的适用原文并同步整课引用"
                complete = False
            original = reply["sessions"][pos]["blocks"][i]
            if pace is not None:
                pace.apply(block, block.get("subpurpose") or goal["purpose"])
            elif original.get("distance_basis") is not None and "distance_basis" not in block:
                flags.append(f"{day} {key} 历史估距不适用，未使用该估算")
            # 复用原有单课强度、课例与明确上限检查。周预估不作为单课硬限制。
            kind = goal["kind"]
            # 兼容旧周规划把有氧持续跑归到体能的情况。只有明确指定跑法、单位可比、
            # 实际安排也是跑步时，按跑步复算并标记分类冲突，不覆写原周目标。
            if (kind == "conditioning" and block["type"] == "running"
                    and (goal.get("amount") or {}).get("unit") in ("m", "min")
                    and any(name in goal.get("intensity", "") for name in ("持续跑", "轻松跑", "有氧跑"))):
                kind = "run"
                flags.append(f"{day} {key} 周类别为体能，强度说明和课表均为跑步，已按跑步统计，请复核分类")
            assigned[key] = dict(goal, kind=kind, estimated=True, goal_id=key, event_m=event, dates=[day],
                                 effort="hard" if row.get("high_intensity") else "easy",
                                 unit=("m" if kind == "run" else "sets") if formal else
                                 (goal.get("amount") or {}).get("unit", "qualitative"))
        # 缺目标或强度时不能推断训练量，仍继续检查其余日期。
        if not complete or "high_intensity" not in row:
            continue
        work = []
        try:
            _check_session(row, assigned, amounts, work, flags, sources)
        except InvalidOutline as error:
            if not error.fields:
                raise
            errors.update(error.under("sessions", pos).fields)
            continue
        runs.extend(work)
        sessions, parts = daily.setdefault(day, ([], []))
        sessions.append(row)
        parts.extend(work)

    if errors:
        raise InvalidOutline("；".join(dict.fromkeys(errors.values())), fields=errors)
    if not trained and week["training_days"]:
        raise DayConflict("整周未安排任何训练，请说明缺少的依据", payload["batch"]["slots"])
    checks = []
    for key, goal in goals.items():
        values = amounts[key]
        actual = distance_sum([v for items in values.values() for v in items])
        expected = goal.get("amount")
        checks.append(dict(goal_id=key, days=len(values), expected_days=goal["days"], expected=expected,
                           actual=actual["range_m"], known_range=actual["known_range"],
                           status=volume_status(actual, expected) if values else "missing"))
        if formal:
            checks[-1]["unit"] = "m" if goal["kind"] == "run" else "sets"
            if values:
                checks[-1]["status"] = "recorded" if actual["range_m"] else "unknown"
    # 比赛、热身、放松和组间恢复不计正式跑量。无跑步段与有跑步段但未知距离不同。
    total = planned_volume(rows, runs)["work" if formal else "total"]
    if formal and not runs:
        total = distance_sum([0])
    compare = work_status if formal else volume_status
    check = dict(week=week["week"], training_days=len(trained), expected_days=week["training_days"],
                 hard_days=len(hard), expected_hard_days=week["hard_days"], purposes=checks,
                 total=total, expected_m=week["total_goal_m"], total_status=compare(total, week["total_goal_m"]),
                 daily_volume={d: planned_volume(items, work) for d, (items, work) in daily.items()},
                 model_notes=list(gaps), flags=flags)
    if formal:
        for volume in check["daily_volume"].values():
            volume["total"] = volume["work"]
    return dict(status="draft", sessions=rows, checks=check)
