"""目的分配与整周各类天数冲突时，只复核当前周，原草稿始终保留到校验成功。"""

import re

from racecoach.domain.plan_capacity import ordinal
from racecoach.domain.plan_outline import InvalidOutline
from racecoach.domain.weekly_load import (VolumeConflict, apply_dates, checked_weekly, date_options,
                                           date_shortfall, remaining_goal)
from racecoach.domain.weekly_overview import Goal, validate_overview


DAY_FIELDS = ("training_days", "running_days", "strength_days", "hard_days")


def _assignments(targets):
    """由前后段最终日期汇总每天的训练目的，避免模型重新抄写时多排一天或遗漏项目。"""
    days = {}
    for target in targets:
        for day in target["dates"]:
            days.setdefault(day, []).append({k: target[k] for k in ("kind", "purpose", "effort")})
    return dict(sorted(days.items()))


def _candidates(draft, payload):
    """只比较当前段可达的天数。保留原训练刺激，不因搜索超限自动降低目标。"""
    goal = payload["overall_goals"][0]
    targets = draft["weeks"][0]["targets"]
    window = payload["windows"][0]
    counts = {k: goal[k] for k in DAY_FIELDS}
    # 重点频率和跑步日可能同时冲突。先求能满足单课约束的最小降幅，
    # 再在这个基础上考虑跑步、力量与总训练日，不因搜索预算耗尽而减少重点刺激。
    base = counts
    if date_shortfall(draft, payload):
        for n in range(goal["hard_days"] - 1, 0, -1):
            revised = dict(goal, hard_days=n)
            revised["remaining"] = remaining_goal(revised, goal["prior"])
            if not date_shortfall(draft, dict(payload, overall_goals=[revised])):
                base = dict(counts, hard_days=n)
                break
        else:
            return goal, []
    alternatives = [base]
    if not goal["later_days"]:
        # 最后一段已经没有可借用的后续日期。全跑步段的训练日与跑步日必然相等。
        # 用原草稿实际日期并集提出一个可验证的方案，同时尝试保留原总训练天数。
        left = remaining_goal(dict(goal, total_goal_m=None), goal["prior"] + targets)
        actual = {k: goal[k] - left[k] for k in DAY_FIELDS}
        for kind, key in (("run", "running_days"), ("strength", "strength_days")):
            if all(t["kind"] == kind for t in targets):
                diff = goal["remaining"]["training_days"] - goal["remaining"][key]
                if diff:
                    alternatives.extend([dict(base, **{key: goal[key] + diff}),
                                         dict(base, training_days=goal["training_days"] - diff)])
        alternatives.append(dict(actual, hard_days=base["hard_days"]))

    options = []
    # 保留周上限和已有前段。不得用新增重点日解围。非重点频率的任何改变也须模型明确批准。
    for proposal in alternatives:
        days = proposal["training_days"]
        if (proposal == counts or not 0 < days <= goal["max_days"]
                or not 0 <= proposal["hard_days"] <= goal["hard_days"]
                or any(not int(goal[k] > 0) <= proposal[k] <= days for k in DAY_FIELDS)
                or any(o["counts"] == proposal for o in options)):
            continue
        revised = dict(goal, **proposal)
        revised["remaining"] = remaining_goal(revised, goal["prior"])
        if min(revised["remaining"].values()) < 0 or revised["remaining"]["training_days"] > len(window["slots"]) + goal["later_days"]:
            continue
        trial = dict(payload, overall_goals=[revised])
        if date_shortfall(draft, trial):
            continue
        choices = date_options(draft, trial)
        options.extend(dict(**proposal, counts=proposal, dates=d) for d in choices[:4])
        if len(options) >= 12:
            break
    return goal, options


def reconcile_week(issue, payload, prompts, overview, sources, evidence, calendar, invoke):
    """用原周引用和本段原句复核天数或跑量。仅返回候选修订，不就地改动上游结果。"""
    number = payload["windows"][0]["week"]
    original = overview[number]
    draft = issue["draft"]

    def stop(message):
        """保留可追查的冲突和停止原因，阻止不完整安排进入每日排课。"""
        return dict(status="insufficient", weeks=[], gaps=[issue["conflict"] + message])

    if "adjustment" in original:
        return stop("本周已经复核过，仍存在冲突。")
    if issue.get("volume"):
        # 不能靠把本周目标改成任意数字过关。唯一候选必须来自可复算的原始工作段与辅助跑。
        current = payload["overall_goals"][0]
        counts = {k: current[k] for k in DAY_FIELDS}
        options = [dict(**counts, counts=counts, total_goal_m=issue["volume"],
                        dates=[t["dates"] for t in draft["weeks"][0]["targets"]])]
    else:
        current, options = _candidates(draft, payload)
    # 日期可行并不保证跑量可行。先复算每个候选，再让模型一次判断天数与总量。
    # 只接受由当前草稿复算得出的范围，外部传入的旧估计不能直接作为新目标。
    verified = []
    for option in options:
        proposal = dict(current, **option["counts"])
        proposal["remaining"] = remaining_goal(proposal, current["prior"])
        trial = dict(payload, overall_goals=[proposal])
        try:
            checked_weekly(apply_dates(draft, {"dates": option["dates"]}), trial)
        except VolumeConflict as exc:
            if not exc.volume:
                continue
            option["total_goal_m"] = exc.volume
        except InvalidOutline:
            continue
        else:
            option.pop("total_goal_m", None)
        option["assignments"] = _assignments(current["prior"] + apply_dates(
            draft, {"dates": option["dates"]})["weeks"][0]["targets"])
        verified.append(option)
    options = verified
    if not options:
        return stop("未找到保留其他周目标和训练目的的可行方案。")

    # 周目标和分配阶段使用不同的引用编号。只复用原周实际引用的资料，重新经过授权检查。
    refs = list(dict.fromkeys(original["evidence_ids"]))
    chunks = {s["id"]: s["chunk_id"] for s in sources}
    available = {h["id"]: h for group in evidence for h in group}
    if not refs or any(chunks.get(ref) not in available for ref in refs):
        return stop("原周目标依据不完整。")
    hits = [available[chunks[ref]] for ref in refs]
    aliases = {f"V{i}": ref for i, ref in enumerate(refs, 1)}
    targets = draft["weeks"][0]["targets"]
    quotes = {t["quote"] for t in targets}
    constraints = {k: v for s in payload["sources"] for k, v in s.get("passages", {}).items() if k in quotes}
    neighbors = [{k: w[k] for k in ("week", "objective", "total_goal_m", "hard_days", "recovery")}
                 for n, w in overview.items() if abs(number - n) == 1]
    data = dict(conflict=issue["conflict"], goal=dict(original, evidence_ids=list(aliases)),
                windows=payload["windows"], options=options, targets=targets, constraints=constraints,
                distance_plan=draft["weeks"][0].get("distance_plan"), prior_m=current.get("prior_m"),
                neighbors=neighbors, prior=payload["overall_goals"][0]["prior"], notes=issue["notes"],
                athlete=payload.get("athlete"), running_reference=payload["running_reference"])
    request = prompts.prepare("reconcile", task=payload["task"], data=data, hits=hits,
                              todo={"goal": f"仅复核第{number}周冲突，逐项核对拟变更天数或总量，依据不足返回 gaps"})

    def validate(reply, context):
        """模型只能选择已验算方案和说明依据。日期、周目标及引用重新按原规则校验。"""
        if not isinstance(reply, dict):
            return stop("复核格式错误。")
        gaps = reply.get("gaps")
        if isinstance(gaps, list) and gaps and isinstance(gaps[0], str):
            return stop(gaps[0][:300])
        fields = {"synthesis", "progression", "recovery", "evidence_ids"}
        index = reply.get("option")
        if set(reply) != fields | {"option"} or type(index) is not int or not 1 <= index <= len(options):
            return stop("未选择有效方案或试图修改其他字段。")
        ids = reply["evidence_ids"]
        if not isinstance(ids, list) or any(not isinstance(k, str) or k not in aliases for k in ids):
            return stop("引用不属于本周原始依据。")
        selected = options[index - 1]
        goal = {k: original[k] for k in Goal.model_fields if k in original}
        goal.update({k: reply[k] for k in fields}, **selected["counts"])
        if "total_goal_m" in selected:
            goal.update(total_goal_m=selected["total_goal_m"], volume_change=None)
        revised = dict(current, **selected["counts"], total_goal_m=goal["total_goal_m"])
        revised["remaining"] = remaining_goal(revised, current["prior"])
        trial = dict(payload, overall_goals=[revised])
        # 用整周可练日复核周目标，再用本段日期复核前后段、比赛与相邻周的恢复限制。
        days = {ordinal(d) for _, part in calendar if part["week"] == number for d in part["slots"]}
        try:
            result, _ = validate_overview(dict(status="draft", weeks=[goal], gaps=[]),
                                          dict(context, windows=[original]), {number: days}, None)
            segment = checked_weekly(apply_dates(draft, {"dates": selected["dates"]}), trial)
        except InvalidOutline as exc:
            return stop(f"复核未通过。{exc}")
        revision = {**original, **result["weeks"][0]}
        revision["evidence_ids"] = [aliases[key] for key in revision["evidence_ids"]]
        # 允许引用真实赛日或历史周作依据。发现具体训练日期时，仅退回对应说明，
        # 不允许文字纠错重选方案、改动剂量或绕过已通过的日历校验。
        scheduled = selected["assignments"]
        date_errors = {}
        for field in ("progression", "recovery", "synthesis"):
            for day in scheduled:
                month, number_in_month = map(int, day.split("-")[1:])
                if day in revision[field] or re.search(
                        rf"(?<!\d)0?{month}月0?{number_in_month}[日号]", revision[field]):
                    date_errors[(field,)] = "只说明依据、适用条件和恢复原则，删除具体训练日期和逐日安排。不能增删课程。"
                    break
        if date_errors:
            raise InvalidOutline("只需修正复核说明中的具体训练日期", fields=date_errors)
        revision["adjustment"] = dict(assignments=selected["assignments"], previous_hard_days=original["hard_days"], reason=issue["conflict"],
                                      previous_days={k: original[k] for k in DAY_FIELDS})
        if "total_goal_m" in selected:
            revision["adjustment"]["previous_total_goal_m"] = original["total_goal_m"]
        if issue["notes"]:
            segment["weeks"][0]["uncertainty_notes"] = issue["notes"]
        if issue["shared"]:
            segment["weeks"][0]["shared_targets"] = issue["shared"]
        return dict(segment, revision=revision)

    return invoke(request, validate)
