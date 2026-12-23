"""在副本上按生成时的日历、资料和个人记录重验每一周，再重新计算跨周负荷。"""

from copy import deepcopy

from pydantic import ValidationError

from racecoach.domain.running_volume import check_revised_goal, recovery_steps
from racecoach.domain.daily_fields import prefix_sources
from racecoach.domain.daily_plan import validate_daily
from racecoach.domain.plan_numbers import week_changes
from racecoach.domain.plan_facts import contradiction, week_error
from racecoach.domain.plan_outline import InvalidOutline
from racecoach.domain.planned_load import planned_weeks
from racecoach.domain.weekly_overview import Volume


def _check_week(week):
    """保留原目的和比赛，调整后的预估仍受个人可用天数限制。"""
    days, hard = week["training_days"], week["hard_days"]
    if (type(days) is not int or type(hard) is not int or not 0 <= hard <= days <= week["max_days"]
            or bool(days) != bool(week["purposes"]) or any(g["days"] > days for g in week["purposes"])):
        raise InvalidOutline("修订后训练日、重点日或目的天数冲突")
    if week["total_goal_m"] is not None:
        try:
            goal = Volume.model_validate(week["total_goal_m"])
        except ValidationError:
            raise InvalidOutline("周目标须为正数米数区间") from None
        if not days or goal.minimum > goal.maximum:
            raise InvalidOutline("周预估范围或训练天数无效")


def _raw_session(row, prefix):
    """移除上次计算的派生值，恢复本周来源编号，避免旧总量进入新计算。"""
    raw = deepcopy(row)
    for key in ("id", "phase_id", "week"):
        raw.pop(key)
    if raw["kind"] == "training":
        refs = raw.get("evidence_ids")
        if not isinstance(refs, list) or not all(isinstance(k, str) for k in refs):
            raise InvalidOutline("新增训练缺少有效来源")
        for field in ("evidence_ids", "warmup_ids", "cooldown_ids"):
            if field in raw:
                if not isinstance(raw[field], list) or not all(isinstance(k, str) for k in raw[field]):
                    raise InvalidOutline("课次引用必须为编号列表")
                raw[field] = [k.removeprefix(prefix) for k in raw[field]]
        if not isinstance(raw.get("blocks"), list):
            raise InvalidOutline("新增训练缺少练习")
        for block in raw["blocks"]:
            if not isinstance(block, dict) or not isinstance(block.get("source_id"), str):
                raise InvalidOutline("新增练习缺少有效来源")
            if block["source_id"].startswith("B") and not block["source_id"].startswith(prefix):
                raise InvalidOutline("工作段须引用当前周的来源")
            block["source_id"] = block["source_id"].removeprefix(prefix)
            if "support_ids" in block:
                ids = block["support_ids"]
                if not isinstance(ids, list) or not all(isinstance(k, str) for k in ids):
                    raise InvalidOutline("补充依据须为资料编号列表")
                block["support_ids"] = [k.removeprefix(prefix) for k in ids]
            # 调整趟数或休息时间后，恢复跑量必须从原始处方重新计算。
            for name in ("between_reps", "between_sets", "after_block"):
                rest = block.get(name)
                if rest is not None and not isinstance(rest, dict):
                    raise InvalidOutline("恢复安排须为单项或组合对象")
                if rest and "steps" in rest and not isinstance(rest["steps"], list):
                    raise InvalidOutline("组合恢复需提供步骤列表")
                for step in recovery_steps(rest):
                    if isinstance(step, dict):
                        step.pop("estimated_m", None)
                        step.pop("pace_source", None)
            block.pop("comparison", None)
            block.pop("estimated_speed_mps", None)
            block.pop("pace_source", None)
            block.pop("estimated_m", None)
    return raw


def recheck(candidate, inputs, history, timezone, entries=()):
    """完整重算，只有全部周通过才由调用方提交。固定赛历和原始来源编号不变。"""
    plan, weekly, schedule = candidate
    phases = {p["id"]: p for p in plan["phases"]}
    catalog = {s["id"]: s for s in schedule["sources"]}
    for payload in inputs.values():
        catalog.update(payload.get("_catalog", {}))
    allowed = set(catalog)
    checks = {c["week"]: c for c in schedule["checks"]}
    for row in [*phases.values(), *weekly["weeks"]]:
        for key in ("objective", "load_strategy", "transition_criteria", "basis"):
            if key in row and not (key == "load_strategy" and row[key] is None):
                if not isinstance(row[key], str) or not row[key].strip() or len(row[key]) > 800:
                    raise InvalidOutline("阶段或周目标说明无效")
                if error := week_error(row[key], row, entries):
                    raise InvalidOutline(error)
    for session in schedule["sessions"]:
        # 局部排课只看到邻近赛程，集中修改后还要用完整赛历核对新说明。
        for field in ("reason", "purpose"):
            if error := contradiction(session.get(field), entries):
                raise InvalidOutline(error)
    for week in weekly["weeks"]:
        number = week["week"]
        _check_week(week)
        week.pop("changes", None)
        for stage in week["stages"]:
            phase = phases[stage["id"]]
            stage.update(objective=phase["objective"], load_strategy=phase["load_strategy"])
        if number not in inputs:
            if week["training_days"] or any(r["kind"] == "training" and r["week"] == number
                                            for r in schedule["sessions"]):
                raise InvalidOutline("无法复核没有原始输入的训练周")
            continue
        payload = inputs[number]
        target = dict(payload["week_goal"], **{k: week[k] for k in ("training_days", "hard_days", "total_goal_m")})
        # 保留原排课时的来源权限，用最新目的量复算，防止修改后又与旧目标比较。
        amounts = {g["id"]: g.get("amount") for g in week["purposes"]}
        target["purposes"] = [dict(g, amount=amounts[g["id"]]) for g in target["purposes"]]
        rows = [r for r in schedule["sessions"] if r["week"] == number and r["kind"] in ("training", "rest")]
        prefix = f"B{number}-"
        draft = dict(status="draft", sessions=[_raw_session(r, prefix) for r in rows], gaps=[])
        result = validate_daily(draft, dict(payload, week_goal=target), pace=payload.get("_pace"))
        # 集中修改不能绕过当周的核对。旧版含辅助跑的草稿沿用原校验。
        previous = checks[number].get("expected_m")
        if week.get("work_only") and previous and previous != week["total_goal_m"]:
            check_revised_goal(previous, week["total_goal_m"], result["checks"]["total"]["range_m"])
        if (week.get("work_only") and checks[number]["total_status"] in ("above", "below")
                and result["checks"]["total_status"] == "unknown"):
            raise InvalidOutline("不能用未知跑量消除已经确认的偏差")
        # 不允许同日两练通过互换开始时间交换课次身份。
        for old, new in zip(rows, result["sessions"], strict=True):
            if (old["date"], old.get("start")) != (new["date"], new.get("start")):
                raise InvalidOutline("修订改变了课次顺序")
            if new["kind"] == "training":
                for field in ("evidence_ids", "warmup_ids", "cooldown_ids"):
                    if field in new:
                        new[field] = [prefix+k for k in new[field]]
                if not set(new["evidence_ids"]) <= allowed:
                    raise InvalidOutline("新增课程只可使用本周已核验来源")
                for b in new["blocks"]:
                    prefix_sources(b, prefix)
            identity = {k: old[k] for k in ("id", "week", "phase_id")}
            old.clear()
            old.update(new, **identity)
        # 原先报告的知识缺口仍供下一轮核对，不能因程序重算而悄悄消失。
        result["checks"]["model_notes"] = checks[number].get("model_notes", [])
        checks[number] = result["checks"]
    metric = "work_median_m" if any(w.get("work_only") for w in weekly["weeks"]) else "observed_median_m"
    week_changes(weekly["weeks"], weekly["running_reference"].get(metric))
    used = {k for row in schedule["sessions"] for k in row.get("evidence_ids", [])}
    schedule["sources"] = [ref for k, ref in catalog.items() if k in used]
    schedule["checks"] = list(checks.values())
    schedule["weeks"] = planned_weeks(schedule["sessions"], timezone, history)
