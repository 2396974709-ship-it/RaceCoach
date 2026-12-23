"""把已确认的训练整理为可追溯的负荷报告，各指标按原有口径汇总。"""

import json
from collections import defaultdict
from collections.abc import Iterable
from collections.abc import Mapping

from racecoach.domain.running_volume import history_distance
from racecoach.domain.intake import CATALOG, ENTRY_FIELDS, preferred_laps, same_source_session
from racecoach.domain.load_distribution import _combine_metrics, distribution, purpose_totals

LOWER_BODY = {row[0] for row in CATALOG["exercises"]["strength"] if row[-1] == "下肢"}

# 现有体能目录均含下肢练习，只提示相邻刺激，不据此认定强度。
LOWER_BODY.update(row[0] for row in CATALOG["exercises"]["conditioning"])
EXERCISES = ENTRY_FIELDS
AMOUNTS = {"reps": "reps_per_set", "distance_m": "distance_m_per_set", "duration_ms": "active_duration_ms_per_set"}


def _metric(values: Iterable[int | float | None]) -> dict:
    """同时返回已知合计和记录覆盖数。空集合、未知和实测零分开表示。"""
    items = list(values)
    known = [value for value in items if value is not None]
    return {"value": sum(known) if known else None, "known": len(known), "total": len(items)}


def _repeated_metric(value: int | None, count: int) -> dict:
    """同量录入的多个跑动或恢复，直接乘趟数，避免生成重复明细。"""
    return {"value": value * count if value is not None and count else None,
            "known": count if value is not None else 0, "total": count}


def _sprint_groups(data: dict) -> list[dict]:
    """把手填的同量多趟和从分圈保存的单趟整理为可对照的明细。"""
    blocks = {row["work_block_id"]: row for row in data.get("work_blocks", [])}
    groups = []
    for group in data.get("sprint_groups", []):
        bouts = [blocks[key] for key in group.get("work_block_ids", []) if key in blocks]
        reps = group.get("reps") if not bouts else len(bouts)
        if not reps:
            continue
        distance = group.get("distance_m_per_rep")
        duration = group.get("duration_ms_per_rep")
        groups.append({
            "purpose": group.get("purpose"), "intensity": group.get("actual_intensity"), "reps": reps,
            "confirmed_rep_m": distance if not bouts else None,
            "distance_m": _metric(row["distance_m"] for row in bouts) if bouts else _repeated_metric(distance, reps),
            "duration_ms": _metric(row["duration_ms"] for row in bouts) if bouts else _repeated_metric(duration, reps),
            "recovery_ms": _metric(row["recovery_ms"] for row in bouts) if bouts
            else _repeated_metric(group.get("recovery_ms"), reps - 1),
            "recovery_ms_per_rep": group.get("recovery_ms"),
            "bouts": [{key: row.get(key) for key in ("distance_m", "duration_ms", "recovery_ms")} for row in bouts],
        })
    return groups


def _running(source: str, kind: str, laps: list[dict], details: dict, distance: int | None, sprints: list[dict]) -> dict | None:
    """优先用整课正式跑量。仅确定了部分跑动时，将合计标为不完整。"""
    if kind != "run" and not sprints:
        return None
    if source == "combined":
        amount = details.get("running_distance_m")
        return {"value": amount, "complete": amount is not None and bool(details.get("running_distance_complete")),
                "basis": "confirmed_segments", "reason": None if details.get("running_distance_complete") else "部分分段用途或距离未确认"}
    if source == "manual" and kind == "run" and distance is not None:
        return {"value": distance, "complete": True, "basis": "manual_total", "reason": None}

    # 高驰的活动总距离可能含热身、恢复或放松。已标用途的来源分圈可以提供正式距离。
    formal = [lap.get("distance_m") for lap in laps if lap.get("phase") == "work"
              or (lap.get("phase") == "recovery" and lap.get("recovery_kind") == "jog")]
    complete = bool(laps) and all(lap.get("phase") and lap.get("distance_m") is not None
                                  and (lap["phase"] != "recovery" or lap.get("recovery_kind")) for lap in laps)
    if complete and (distance is None or sum(lap["distance_m"] for lap in laps) == distance):
        return {"value": sum(formal), "complete": True, "basis": "coros_classified_laps", "reason": None}

    if source == "coros":
        # 单条补录可同时有已引用的分圈和手填组。只累计能追溯且互不重复的正式圈。
        if details.get("work_blocks"):
            # 补录可能使用另一套分圈。此时只取补录已确认的工作趟，避免把两套分圈相加。
            values = [row["distance_m"] for row in details["work_blocks"]]
        else:
            values = formal
    else:
        values = [group["distance_m"]["value"] for group in sprints]
    return {"value": _metric(values)["value"], "complete": False, "basis": "known_work",
            "reason": "仅部分跑动已确认，或缺少可区分用途的分圈"}


def _estimated_running(formal: dict | None, devices: list[dict]) -> dict | None:
    """一堂课只选一个距离。正式跑量齐全时优先，否则用所有跑步来源的设备总距离。"""
    if formal is None:
        return None
    if formal["complete"]:
        return {"value": formal["value"], "basis": "formal"}
    distances = [item["distance_m"] for item in devices if item["kind"] == "run"]
    # 归课中只汇总跑步来源。任一跑步来源缺距离时，设备数据还不足以估算整堂课。
    if distances and all(value is not None for value in distances):
        return {"value": sum(distances), "basis": "coros"}
    return {"value": None, "basis": "unavailable"}


def _session(row: Mapping) -> dict:
    """读取一堂当前可见训练。旧补录只在仍是同一堂课时沿用已确认的动作。"""
    raw = json.loads(row["data_json"])
    source, version = row["source"], row["version"]
    kind = raw.get("kind", "other")
    stale = row["supplement_version"] is not None and row["base_version"] != version
    if source == "coros":
        supplement = json.loads(row["supplement_json"]) if row["supplement_json"] else {}
        details = supplement if not stale else {}
        # 动作、组数和每组用量属于这堂课，和设备补齐时间或心率无关；分圈和主观负荷继续单独核对。
        same_session = stale and same_source_session(
            {"timezone": row["base_timezone"], "local_date": row["base_day"], "starts_at": row["base_start"]},
            dict(row), previous_kind=row["base_kind"], current_kind=raw.get("kind"),
        )
        exercise_details = supplement if same_session else details
        devices = [{"activity_id": row["activity_id"], "source_version": version,
                    "kind": raw.get("kind", "other"), "sport_name": raw.get("sport_name"),
                    "distance_m": row["distance_m"], "duration_ms": row["duration_ms"],
                    "load": raw.get("coros_training_load")}]
    elif source == "combined":
        details = exercise_details = raw
        devices = [{**{key: item.get(key) for key in ("activity_id", "source_version", "kind", "sport_name",
                                                      "distance_m", "duration_ms")},
                    "load": item.get("metrics", {}).get("coros_training_load")}
                   for item in raw.get("source_snapshots", [])]
    else:
        details, devices = raw, []
        exercise_details = details
    sprints = _sprint_groups(details)
    laps = preferred_laps(raw, row["distance_m"]) if source == "coros" and kind == "run" else []
    formal_running = _running(source, kind, laps, details, row["distance_m"], sprints)
    # 没标目的时只采纳设备明确的工作圈。分圈不等于独立趟次。
    work = [] if sprints else [lap for lap in laps if lap.get("phase") == "work"]
    exercises = {key: exercise_details.get(field, []) for key, field in EXERCISES.items()}
    return {
        "activity_id": row["activity_id"], "version": version, "source": source, "local_date": row["local_date"],
        "starts_at": row["starts_at"], "ends_at": row["ends_at"] if "ends_at" in row.keys() else None,
        "strength_goal": exercise_details.get("strength_goal"), "kind": kind, "sport_name": raw.get("sport_name"),
        "supplement_version": row["supplement_version"] if details or any(exercises.values()) else None,
        "needs_review": bool(stale or row["needs_review"]),
        "rpe": details.get("rpe"), "session_duration_ms": details.get("session_duration_ms"),
        "observed_duration_ms": details.get("session_duration_ms") or row["duration_ms"],
        "observed_distance_m": row["distance_m"], "srpe": details.get("srpe"),
        "plan_distance": history_distance(source, formal_running, devices, laps, details,
                                          stale or row["needs_review"]),
        "formal_running_m": formal_running,
        "estimated_running_m": _estimated_running(formal_running, devices),
        "coros_load": _metric(item["load"] for item in devices), "device_activities": devices,
        "sprint_groups": sprints,
        "unlabelled_work": {"kind": "run", "purpose": None, "reps": None,
                            "distance_m": _metric(x.get("distance_m") for x in work),
                            "duration_ms": _metric(x.get("duration_ms") for x in work),
                            "recovery_ms": _metric([])} if work else None,
        "exercises": exercises,
    }


def _exercise_totals(sessions: list[dict]) -> list[dict]:
    """按类别、动作和单位统计训练量，缺组数或每组用量的行列为缺项。"""
    groups = defaultdict(list)
    for session in sessions:
        for kind, items in session["exercises"].items():
            for item in items:
                # 同一动作可用不同单位录入，保留并分开统计每一种单位。
                exercise = item.get("exercise_key") or item.get("drill_key")
                unit = next((unit for unit, field in AMOUNTS.items() if field in item), None)
                groups[(kind, exercise, unit)].append(item)
    result = []
    for (kind, exercise, unit), items in groups.items():
        counts = [item.get("set_count") for item in items]
        sizes = [item.get(AMOUNTS.get(unit)) for item in items]
        amounts = [count * size if count is not None and size is not None else None
                   for count, size in zip(counts, sizes)]
        # 同一动作各组用量相同时才能说“每组多少”，否则只给可核对的合计。
        per_set = sizes[0] if len(set(sizes)) == 1 else None
        result.append({"kind": kind, "exercise": exercise, "unit": unit, "amount": _metric(amounts),
                       "sets": _metric(counts), "per_set": per_set})
    return result


def load_record(session: dict) -> dict:
    """提取一堂课可核实的目的和刺激。保留未分组课，不把总距离分摊给部分工作段。"""
    groups = [] if session["needs_review"] else session["sprint_groups"]
    parts = [dict(group, kind="run") for group in groups]
    if session["unlabelled_work"] and not session["needs_review"]:
        parts.append(session["unlabelled_work"])
    exercises = session["exercises"]
    for kind, items in exercises.items():
        if (items or (kind == "strength" and session["strength_goal"])) and not session["needs_review"]:
            parts.append({"kind": kind, "purpose": session["strength_goal"] if kind == "strength" else None})
    # 目的、心率或自评分档都不足以认定整课强度。全力段只表示本课有已知高强度刺激。
    high = True if any(g["intensity"] == "all_out" for g in groups) else None
    legs = any((x.get("exercise_key") or x.get("drill_key")) in LOWER_BODY
               for kind in ("strength", "conditioning") for x in exercises[kind])
    return {"id": session["activity_id"], "local_date": session["local_date"],
            "starts_at": session["starts_at"], "ends_at": session["ends_at"],
            "parts": parts, "high": high, "repeated": sum(g["reps"] for g in groups) > 1,
            "legs": not session["needs_review"] and legs}


def summarize_load(rows: Iterable[Mapping], *, previous: list[dict] | None = None) -> dict:
    """汇总区间内的训练。工作段、项目距离、主观负荷和设备负荷分别使用自己的单位。"""
    sessions = [_session(row) for row in rows]
    records = [load_record(s) for s in sessions]
    running = [row["formal_running_m"] for row in sessions if row["formal_running_m"] is not None]
    formal = {**_metric(row["value"] for row in running), "complete": sum(row["complete"] for row in running)}
    estimates = [row["estimated_running_m"] for row in sessions if row["estimated_running_m"] is not None]
    estimated = {**_metric(row["value"] for row in estimates),
                 "formal_count": sum(row["basis"] == "formal" for row in estimates),
                 "coros_count": sum(row["basis"] == "coros" for row in estimates)}
    sports = defaultdict(list)
    sprint = defaultdict(list)
    for row in sessions:
        # 混合归课的总时长包含多个项目，周报单列，逐课仍可查看各原始活动。
        kinds = {item["kind"] for item in row["device_activities"] if item["kind"]}
        sport = "mixed" if len(kinds) > 1 else row["kind"]
        sports[sport].append(row)
        for group in row["sprint_groups"]:
            sprint[(group["purpose"], group["intensity"])].append(group)
    return {
        "sessions_without_purpose": sum(not any(p["purpose"] for p in r["parts"]) for r in records),
        "purposes": purpose_totals(records), "distribution": distribution(records, previous),
        "session_count": len(sessions), "formal_running_m": formal, "estimated_running_m": estimated,
        "srpe": _metric(row["srpe"] for row in sessions),
        "coros_load": _metric(device["load"] for row in sessions for device in row["device_activities"]),
        "sports": [{"kind": kind, "session_count": len(items),
                    "duration_ms": _metric(row["observed_duration_ms"] for row in items),
                    "distance_m": _metric(row["observed_distance_m"] for row in items)
                    if kind in {"cycling", "swimming"} else None}
                   for kind, items in sports.items()],
        "sprints": [{"purpose": purpose, "intensity": intensity,
                    "reps": sum(item["reps"] for item in items),
                    "distance_m": _combine_metrics(item["distance_m"] for item in items),
                    "duration_ms": _combine_metrics(item["duration_ms"] for item in items),
                    "recovery_ms": _combine_metrics(item["recovery_ms"] for item in items)}
                   for (purpose, intensity), items in sprint.items()],
        "exercises": _exercise_totals(sessions), "sessions": sessions,
    }
