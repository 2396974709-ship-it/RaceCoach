"""备赛专用跑量口径。全部距离以米计，区间仅在所有组成部分都有依据时返回。"""

from collections import Counter
from math import isfinite

from racecoach.domain.plan_outline import InvalidOutline


def distance_sum(values: list) -> dict:
    """逐项累加确定值或上下限。未知项保留计数，已知小计不冒充总量。"""
    known = [v if isinstance(v, (tuple, list)) else (v, v) for v in values if v is not None]
    low = sum(v[0] for v in known)
    high = sum(v[1] for v in known)
    complete = len(known) == len(values)
    return dict(known=len(known), total=len(values), known_range=[low, high] if known else None,
                range_m=[low, high] if complete and values else None)


def history_distance(source, formal, devices, laps, details, stale):
    """一堂只计一次。分段齐全优先实际跑动，否则整课回退设备距离，绝不把工作距离当总量。"""
    if formal is None:
        return None
    runs = [d for d in devices if d["kind"] == "run"]
    ids = {d["activity_id"] for d in runs}
    device = sum(d["distance_m"] for d in runs) if runs and all(d["distance_m"] is not None for d in runs) else None
    if stale:
        # 单条活动有最新设备版本时仅放弃过期补录，归课的旧快照则不能继续使用。
        if source == "coros" and device is not None:
            return dict(total_m=device, work_m=None, basis="高驰估算")
        return dict(total_m=None, work_m=None, basis="待复核")
    if source == "combined":
        parts = [s for s in details.get("segments", []) if not s.get("between_activities")
                 and s.get("source_activity_id") in ids]
    else:
        parts = laps
    work = formal["value"] if source == "manual" and formal["complete"] else None
    if parts and all(s.get("phase") in ("warmup", "cooldown", "work", "recovery", "other") for s in parts):
        rows = [s for s in parts if s["phase"] == "work"]
        if all(s.get("distance_m") is not None for s in rows) and (
                source == "combined" or formal["complete"]):
            work = sum(s["distance_m"] for s in rows)
        # 已归课的完整分段包含用户确认距离。未归课的设备圈必须与整课一致。
        classified = all(s["phase"] != "recovery" or s.get("recovery_kind") for s in parts)
        running = [s for s in parts if s["phase"] in ("work", "warmup", "cooldown")
                   or (s["phase"] == "recovery" and s.get("recovery_kind") == "jog")]
        if classified and (source == "combined" or formal["complete"]) and all(
                s.get("distance_m") is not None for s in running):
            return dict(total_m=sum(s["distance_m"] for s in running), work_m=work, basis="分段")
    return dict(total_m=device, work_m=work, basis="高驰估算" if device is not None else "未知")


def historical_volume(sessions: list[dict]) -> dict:
    """保留跑步日数和来源分布，按课统计覆盖率，缺失课不补零。"""
    runs = [s for s in sessions if s["plan_distance"] is not None]
    values = [s["plan_distance"] for s in runs]
    return dict(total=distance_sum([v["total_m"] for v in values]),
                work=distance_sum([v["work_m"] for v in values]),
                sources=dict(Counter(v["basis"] for v in values)),
                running_days=len({s["local_date"] for s in runs}))


def planned_volume(days: list[dict], runs: list[dict]) -> dict:
    """工作段只算一次。热身、放松及慢跑恢复计入总量；比赛另列，不把目标成绩换算成训练量。"""
    work = [r["distance_m"]["value"] if r["distance_m"]["value"] is not None
            else r.get("estimated_m") for r in runs]
    extra = []
    for item in days:
        if item["kind"] != "training":
            continue
        running = [b for b in item["blocks"] if b["type"] == "running"]
        for key in ("warmup_run_m", "cooldown_run_m"):
            if running or key in item:
                extra.append(item.get(key))
        for b in item["blocks"]:
            if b["type"] != "running":
                b = dict(b, reps_per_set=1)
            for key, count in (("between_reps", b["sets"] * (b["reps_per_set"] - 1)),
                               ("between_sets", b["sets"] - 1), ("after_block", 1)):
                recovery = b.get(key) or {}
                for step in recovery_steps(recovery):
                    if count and (step.get("mode") == "jog" or step.get("running")):
                        meters = step.get("distance_m")
                        if meters is not None:
                            extra.append(meters * count)
                        elif step.get("estimated_m"):
                            extra.append([v * count for v in step["estimated_m"]])
                        else:
                            extra.append(None)
    return dict(total=distance_sum(work + extra), work=distance_sum(work),
                race_m=sum(s.get("event_m", 0) for s in days if s["kind"] == "race"))


def recovery_steps(rest):
    """统一单项和组合恢复，保留原文顺序。"""
    return rest.get("steps", [rest]) if rest else []


def recovery_time(rest, work_s):
    """按前一趟、组或整段工作秒数换算比例。返回已知秒数及是否完整。"""
    seconds, complete = 0, True
    for step in recovery_steps(rest):
        if step.get("mode") == "continuous":
            continue
        if step.get("until_hr") or step.get("condition"):
            # 例如达到心率或时间上限即结束，固定量不能算作实际必需时长。
            complete = False
            continue
        ratio = step.get("work_rest_ratio")
        if ratio and work_s:
            seconds += work_s * ratio[1] / ratio[0]
        elif step.get("duration_s"):
            seconds += step["duration_s"]
        else:
            complete = False
    return seconds, complete


def volume_status(actual, expected):
    """比较完整区间。缺数据时保留已知小计，已知量就超过上限时仍能确定偏高。"""
    low, high = actual["known_range"] or (0, 0)
    if not isfinite(high):
        raise InvalidOutline("周累计超出可计算范围")
    if not expected:
        return "unplanned"
    if low > expected["maximum"]:
        return "above"
    if actual["known"] != actual["total"]:
        return "unknown"
    if high < expected["minimum"]:
        return "below"
    return "within" if expected["minimum"] <= low and high <= expected["maximum"] else "partial"

def work_status(actual, expected):
    """正式工作米数按区间比较。5% 只决定是否请求纠错，绝不扩写原目标。"""
    status = volume_status(actual, expected)
    if status == "below" and (actual["known_range"] or [0, 0])[1] >= expected["minimum"] * 0.95:
        return "near"
    if status == "above" and actual["known_range"][0] <= expected["maximum"] * 1.05:
        return "near" if actual["known"] == actual["total"] else "unknown"
    return status


def check_revised_goal(previous, proposed, actual):
    """防止用扩大区间或照抄课表代替训练依据。新旧均为米，actual 为完整工作量区间。"""
    low, high = proposed["minimum"], proposed["maximum"]
    if not actual or not low <= actual[0] <= actual[1] <= high:
        raise InvalidOutline("修订目标前须有完整工作量，且新预估应能解释课表")
    if [low, high] == actual or high - low > previous["maximum"] - previous["minimum"]:
        raise InvalidOutline("不能照抄课表或扩大目标区间来消除偏差")


def weekly_balance(week):
    """核对整周工作段和辅助跑。每个目的只加一次，计时或未量化的目的留给每日课表估距。"""
    runs = [g for g in week["purposes"] if g["kind"] == "run"]
    work = []
    pending = []
    for goal in runs:
        amount = goal.get("amount") or {}
        if amount.get("unit") == "m":
            work.append([amount["minimum"], amount["maximum"]])
        else:
            pending.append(goal["id"])
            work.append(None)
    auxiliary = week.get("auxiliary_m")
    planned = distance_sum([*work, auxiliary])
    target = week.get("total_goal_m")
    known = planned["known_range"]
    # 仅报告尚未解释的差额。存在未知项时不能据此认定训练量不足，更不能要求补跑。
    gap = max(0, target["minimum"] - known[1]) if target and known else None
    return dict(work_m=distance_sum(work)["known_range"], auxiliary_m=auxiliary, pending=pending,
                accounted_m=known, unexplained_m=gap, status=volume_status(planned, target))
