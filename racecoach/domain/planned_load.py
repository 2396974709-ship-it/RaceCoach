"""复用历史负荷的统计口径，对已校验的逐日草稿进行只读复算。"""

from datetime import datetime, timedelta, timezone
from itertools import groupby
from zoneinfo import ZoneInfo

from racecoach.domain.load_distribution import _combine_metrics, distribution, purpose_totals
from racecoach.domain.running_volume import planned_volume, recovery_time
from racecoach.domain.intake import CATALOG
from racecoach.domain.training_load import AMOUNTS, EXERCISES, LOWER_BODY, _exercise_totals, _metric, _repeated_metric


# 同一目的有中文名称和补录代码时沿用补录代码。来自知识库的新目的可直接使用原名称。
PURPOSES = {**CATALOG["strength_goals"], **CATALOG["sprint_purposes"]}


def assessed_load(timeline: list[dict], activities: list[dict], findings: list[dict]) -> dict:
    """单列有资料依据的关键课推断。只对已核对圈号的工作段求和，避免混入整课距离。"""
    # 同课不同判断可以分别提供目的和强度。冲突值已由评估阶段移除，不能用空值覆盖。
    labels = {}
    for finding in findings:
        if finding.get("finding") == "无法判断" or len(finding["activity_ids"]) != 1 or not finding["evidence_ids"]:
            continue
        values = {k: finding[k] for k in ("training_purpose", "high_intensity") if finding.get(k) is not None}
        if values:
            label = labels.setdefault(finding["activity_ids"][0], {"evidence_ids": []})
            label.update(values)
            label["evidence_ids"] = list(dict.fromkeys(label["evidence_ids"] + finding["evidence_ids"]))
    records = {r["id"]: dict(r) for r in timeline}
    inferred = []
    for item in activities:
        key = item["id"]
        if key not in records:
            continue
        record = records[key]
        work = [s for s in item.get("segments", []) if s["role"] == "work"]
        if len(work) > 1:
            record["repeated"] = True
        if key not in labels:
            continue
        label = labels[key]
        if record["high"] is None:
            record["high"] = label.get("high_intensity")
        # 已确认的组、段或力量目标优先；推断不再追加同一堂的量。
        confirmed = item.get("confirmed", {})
        if any(confirmed.get(k) for k in ("groups", "segments", "strength_goal")):
            continue
        result = {"id": key, "date": item["date"], "purpose": label.get("training_purpose"),
                  "high_intensity": record["high"], "evidence_ids": label["evidence_ids"]}
        if work:
            result["work_m"] = _metric(s["distance_m"] for s in work)
            result["work_ms"] = _metric(round(s["seconds"] * 1000) if s["seconds"] is not None else None
                                        for s in work)
        inferred.append(result)
    ordered = list(records.values())
    return {"key_sessions": inferred, "distribution": distribution(ordered), "timeline": ordered}


def running_metrics(block: dict, purpose: str) -> dict:
    """组内少一次趟间休息，整课块少一次组间休息。配速推算范围独立于确定距离。"""
    sets, reps = block["sets"], block["reps_per_set"]
    count = sets * reps
    seconds = block.get("duration_s")
    target = block["target"]
    intervals = []
    for name, n in (("between_reps", sets * (reps - 1)), ("between_sets", sets - 1),
                    ("after_block", int(bool(block.get("after_block"))))):
        if n:
            # 比例的基准分别是一趟、一组或整段。目标配速不等同于实际用时。
            factor = {"between_reps": 1, "between_sets": reps, "after_block": count}[name]
            duration, known = recovery_time(block[name], (seconds or 0) * factor)
            intervals.append(_repeated_metric(round(duration * 1000) if known else None, n))
    # 组合课有独立辅助目的时按它统计，不能把同一段距离又计入主目的。
    name = (block.get("purpose") if block.get("goal_id") else None) or block.get("sprint_purpose") or block.get("purpose") or purpose
    name = block.get("subpurpose") or name
    result = {"kind": "run", "purpose": PURPOSES.get(name, name),
              "reps": count, "distance_m": _repeated_metric(block.get("distance_m"), count),
              "duration_ms": _repeated_metric(seconds * 1000 if seconds else None, count),
              "recovery_ms": _combine_metrics(intervals)}
    # 目标区间只用于估算，不伪装为精确的实测时间或距离。
    if not seconds and target["unit"] in ("s_per_rep", "s_per_km"):
        scale = count * (block["distance_m"] / 1000 if target["unit"] == "s_per_km" else 1)
        result["estimated_ms"] = [round(scale * target[k] * 1000) for k in ("min", "max")]
    if seconds and target["unit"] == "s_per_km":
        result["estimated_m"] = [seconds * count * 1000 / target[k] for k in ("max", "min")]
    elif seconds and block.get("estimated_speed_mps"):
        # 仅用程序核过的历史或高驰参考速度估距，保留原强度要求。
        result["estimated_m"] = [seconds * count * v for v in block["estimated_speed_mps"]]
    return result


def _record(item: dict, zone: ZoneInfo) -> dict:
    """把当地排课时刻换成 UTC。比赛占位只知道起点，不用目标成绩猜结束时刻。"""
    start = end = None
    if item.get("start"):
        local = datetime.fromisoformat(item["date"] + "T" + item["start"]).replace(tzinfo=zone)
        instant = local.astimezone(timezone.utc)
        start = instant.isoformat()
        if item.get("duration_s"):
            end = (instant + timedelta(seconds=item["duration_s"])).isoformat()
    parts, legs = [], False
    exercises = {kind: [] for kind in EXERCISES}
    for block in item.get("blocks", []):
        if block["type"] == "running":
            parts.append(running_metrics(block, item["purpose"]))
        else:
            # 统一成历史动作使用的米、毫秒、次数，按动作和单位共用同一汇总算法。
            unit = {"distance": "distance_m", "duration": "duration_ms", "reps": "reps"}[block["unit"]]
            exercises[block["type"]].append({
                "exercise_key": block["exercise"], "set_count": block["sets"],
                AMOUNTS[unit]: block["amount"] * (1000 if unit == "duration_ms" else 1),
            })
            legs |= block["exercise"] in LOWER_BODY
            name = block.get("subpurpose") or block.get("purpose") or item["purpose"]
            parts.append({"kind": block["type"], "purpose": PURPOSES.get(name, name)})
    return {"id": item["id"], "local_date": item["date"], "starts_at": start, "ends_at": end,
            "parts": parts, "exercises": exercises, "legs": legs, "high": item.get("high_intensity"),
            "repeated": sum(p.get("reps", 0) for p in parts) > 1}


def planned_weeks(sessions: list[dict], timezone_name: str, previous: list[dict] | None = None) -> list[dict]:
    """按已有计划周编号合并跨阶段批次。只汇总训练，比赛单列并参与相邻时刻核对。"""
    zone = ZoneInfo(timezone_name)
    history = list(previous or [])
    result = []
    for week, batch in groupby(sessions, key=lambda s: s["week"]):
        days = list(batch)
        records = [_record(i, zone) for i in days if i["kind"] in ("training", "race")]
        training = [r for r in records if r["parts"]]
        runs = [p for row in training for p in row["parts"] if p["kind"] == "run"]
        ranges = [p["estimated_m"] for p in runs if "estimated_m" in p]
        result.append({
            "week": week, "start": days[0]["date"], "end": days[-1]["date"],
            "session_count": len(training), "race_count": len(records) - len(training),
            "exercises": _exercise_totals(training),
            "purposes": purpose_totals(training), "distribution": distribution(records, history),
            "running_volume": planned_volume(days, runs),
            "work_distance_m": _combine_metrics(p["distance_m"] for p in runs),
            "work_duration_ms": _combine_metrics(p["duration_ms"] for p in runs),
            "timed_run_estimate_m": [sum(v) for v in zip(*ranges)] or None,
            "timed_runs_without_pace": sum(p["reps"] for p in runs
                                           if p["duration_ms"]["known"] and "estimated_m" not in p),
        })
        history.extend(records)
    return result
