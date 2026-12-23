"""在一个只读快照中准备排课输入。只发送任务内编号和必要指标，原始编号、版本留在本机。"""

import calendar
from collections import Counter
import json
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from racecoach.domain.running_volume import historical_volume
from racecoach.domain.intake import source_lap_groups
from racecoach.domain.profile import ProfileData
from racecoach.domain.race_goals import UPCOMING
from racecoach.domain.training_load import load_record, summarize_load
from racecoach.storage.chat_safety import safety
from racecoach.storage.coros_sync import current_snapshots
from racecoach.storage.database import DEFAULT_TIMEZONE
from racecoach.storage.intake import _transaction
from racecoach.storage.profile_rows import details, read_records
from racecoach.storage.race_goals import _goals
from racecoach.storage.sync_jobs import digest, encode, now_utc
from racecoach.storage.training_load import coverage_complete, load_rows, read_coverage


def _races(goals: list[dict], now: datetime, focus: str | None, links=None) -> dict:
    """默认覆盖全部未来目标。已知开跑时间才按分钟排除过期场次，待晋级场次占位。"""
    today = now.date()
    entries = []
    active = {}
    for goal in goals:
        for row in goal["entries"]:
            day = date.fromisoformat(row["local_date"])
            clock = row["local_start_time"]
            if row["status"] not in UPCOMING or day < today:
                continue
            if day == today and clock and clock < now.strftime("%H:%M"):
                continue
            group = active.setdefault(goal["id"], f"G{len(active)+1}")
            entries.append({**row, "group": group, "primary_event_m": goal["primary_event_m"],
                            "days_left": (day - today).days})
    if not entries:
        return {}
    if focus is None and len(active) == 1:
        focus = next(iter(active))
    if focus not in active:
        raise ValueError("请指定重点比赛目标，或刷新已变更的目标。")
    # 本机单独保留真实目标编号和当时版本。模型只接收 G/E 短编号。
    if links is not None:
        links.extend(dict(id=g["id"], version=g["version"], group=active[g["id"]], focus=g["id"] == focus)
                     for g in goals if g["id"] in active)
    entries.sort(key=lambda x: (x["local_date"], x["local_start_time"] or "23:59", x["seq_in_day"]))
    for i, entry in enumerate(entries):
        entry["id"] = f"E{i+1}"
        if i:
            prev = entries[i-1]
            entry["gap_days"] = entry["days_left"] - prev["days_left"]
            if entry["local_start_time"] and prev["local_start_time"]:
                times = [datetime.fromisoformat(e["local_date"]+"T"+e["local_start_time"])
                         .replace(tzinfo=now.tzinfo).timestamp() for e in (prev, entry)]
                entry["gap_minutes"] = int((times[1]-times[0])/60)
    return {"events_m": sorted({e["event_m"] for e in entries}), "focus": active[focus],
            "entries": entries, "last_date": entries[-1]["local_date"]}


def _athlete(profile: ProfileData, today: date, snapshots: dict) -> dict:
    """成绩保留实测、自估、历史最好之分。超三个月的恢复状态只影响排课默认值。"""
    data = profile.model_dump(mode="json", exclude_none=True, exclude={"preferences"})
    data["personal"]["age_in_year"] = today.year - data["personal"].pop("birth_year")
    for record in data["references"]:
        record.pop("id")
    training = data["training"]
    training["planning_status"] = training["status"]
    if training["status"] == "returning":
        start = profile.training.returned_on
        year, month = divmod(start.month - 1 + 3, 12)
        year += start.year
        limit = date(year, month+1, min(start.day, calendar.monthrange(year, month+1)[1]))
        if today > limit:
            training["planning_status"] = "regular"
    # 只选已解析的指标，不传高驰原始文本、账号信息或位置。
    for name, fields in {
        "fitness": ("predictions", "pace_zones", "running_level", "vo2max", "threshold_heart_rate_bpm",
                    "threshold_pace_ms_per_km", "recovery_pace_fastest_ms_per_km"),
        "training_load": ("base_fitness", "fatigue", "load_impact", "load_ratio", "long_term_load", "short_term_load"),
    }.items():
        if name in snapshots:
            snap = snapshots[name]
            data[name] = {"as_of": snap["fetched_at"][:10],
                          **{k: snap["data"][k] for k in fields if snap["data"].get(k) is not None}}
    return data


def _schemes(raw: dict) -> list[dict]:
    """每套分圈单独编号。只转换毫秒，不按速度猜测分段用途。"""
    result = []
    for i, group in enumerate(source_lap_groups(raw), 1):
        laps = [[n, lap.get("distance_m"), lap["duration_ms"]/1000 if lap.get("duration_ms") is not None else None]
                for n, lap in enumerate(group, 1)]
        phases = {str(n): lap["phase"] for n, lap in enumerate(group, 1) if lap.get("phase")}
        scheme = {"id": f"L{i}", "laps": laps}
        if phases:
            scheme["device_phases"] = phases
        result.append(scheme)
    return result


def _activity(row, session: dict, key: str) -> dict:
    """一堂课保留一次总量。归课采用已确认的段，不二次发送组成它的高驰活动。"""
    raw = json.loads(row["data_json"])
    item = {"id": key, "date": session["local_date"], "starts_at": session["starts_at"], "kind": session["kind"],
            "plan_distance": session["plan_distance"],
            "distance_m": session["observed_distance_m"], "duration_ms": session["observed_duration_ms"],
            "coros_load": session["coros_load"]["value"], "srpe": session["srpe"], "rpe": session["rpe"],
            "avg_hr": raw.get("average_heart_rate_bpm"), "max_hr": raw.get("max_heart_rate_bpm")}
    if session["source"] == "coros":
        item["schemes"] = _schemes(raw)
    if session["needs_review"]:
        item["needs_review"] = True
    else:
        confirmed = {k: v for k, v in session["exercises"].items() if v}
        if session["source"] == "combined":
            confirmed["segments"] = [{k: s[k] for k in ("phase", "distance_m", "duration_ms", "purpose",
                                                          "actual_intensity", "recovery_kind") if s.get(k) is not None}
                                     for s in raw.get("segments", [])]
        elif session["sprint_groups"]:
            confirmed["groups"] = session["sprint_groups"]
        if session["strength_goal"]:
            confirmed["strength_goal"] = session["strength_goal"]
        if confirmed:
            item["confirmed"] = confirmed
    return {k: v for k, v in item.items() if v is not None and v != []}


def _history(rows: list, today: date, coverage: dict) -> dict:
    """滚动 84 天按七天整理。复用周报计算，缺记录的天数不推定为休息。"""
    weeks, activities, previous, timeline = [], [], [], []
    for index in range(12):
        start = today - timedelta(days=83-7*index)
        end = start + timedelta(days=6)
        batch = [r for r in rows if start.isoformat() <= r["local_date"] <= end.isoformat()]
        report = summarize_load(batch, previous=previous)
        current = [load_record(s) for s in report["sessions"]]
        previous.extend(current)
        week = {"start": start.isoformat(), "end": end.isoformat(), "count": len(batch),
                "days_recorded": len({r["local_date"] for r in batch}),
                "complete": coverage_complete(coverage, start, end)}
        # 计划使用与逐日课表一致的总跑量和工作跑量，原周报的混合估算不进入计划。
        week["running_volume"] = historical_volume(report["sessions"])
        for metric in ("coros_load", "srpe"):
            value = report[metric]
            week[metric] = [value["value"], value["known"], value["total"]]
        week["estimated_from_coros"] = week["running_volume"]["sources"].get("高驰估算", 0)
        if report["sprints"]:
            week["sprints"] = [[s["purpose"], s["intensity"], s["reps"], s["distance_m"]["value"]]
                               for s in report["sprints"]]
        if report["exercises"]:
            week["exercises"] = [[s["kind"], s["exercise"], s["unit"], s["amount"]["value"],
                                  s["sets"]["value"], s["per_set"]]
                                 for s in report["exercises"]]
        # 只发送周统计及需要复核的日期，绝不把来源账号或活动主键交给模型。
        dist = report["distribution"]
        if batch:
            week["distribution"] = {
                "max_days": dist["max_consecutive_days"], "max_high_days": dist["max_consecutive_high_days"],
                "known_high": len(dist["high_sessions"]), "unknown_intensity": len(dist["unknown_intensity"]),
                "review_dates": sorted({i["to_date"] for i in dist["intervals"] if i["flags"]}),
            }
            week["sessions_without_purpose"] = report["sessions_without_purpose"]
        if any(p["purpose"] for p in report["purposes"]):
            week["purposes"] = [[p["kind"], p["purpose"], p["session_count"],
                                 p.get("distance_m", {}).get("value"), p.get("duration_ms", {}).get("value")]
                                for p in report["purposes"] if p["purpose"]]
        # 保留明确的逐趟证据，不从总量反推每趟距离。相同距离按目的和自评合并。
        if index >= 8:
            repeats = Counter()
            # 周累计不能作为一堂课的趟数依据，额外保留每次已确认的同目的等距组。
            examples = []
            for session in report["sessions"]:
                if session["needs_review"]:
                    continue
                for group in session["sprint_groups"]:
                    key = (group["purpose"], group["intensity"])
                    if group.get("confirmed_rep_m"):
                        repeats[(*key, group["confirmed_rep_m"])] += group["reps"]
                        examples.append([group["purpose"], group["confirmed_rep_m"], group["reps"]])
                    for bout in group["bouts"]:
                        if bout["distance_m"]:
                            repeats[(*key, bout["distance_m"])] += 1
            if examples:
                week["confirmed_groups"] = examples[-24:]
            if repeats:
                week["confirmed_reps"] = [[*key, count] for key, count in repeats.most_common(24)]
        # 已知小计可能漏趟。只给周规划提供各工作段均已计量的历史。

        doses = []
        for part in report["purposes"]:
            if part["kind"] != "run" or not part["purpose"] or not part["reps"]:
                continue
            for field, unit, divisor in (("distance_m", "m", 1), ("duration_ms", "min", 60000)):
                metric = part[field]
                if metric["value"] and metric["known"] == metric["total"]:
                    doses.append(dict(purpose=part["purpose"], unit=unit, reps=part["reps"],
                                      sessions=part["session_count"], total=metric["value"] / divisor))
        if doses:
            week["measured_work"] = doses
        weeks.append(week)
        # 早八周只保留周汇总，最近四周再读取逐课内容。
        if index < 8:
            continue
        for row, session, record in zip(batch, report["sessions"], current, strict=True):
            key = f"A{len(activities)+1}"
            activities.append(_activity(row, session, key))
            timeline.append(dict(record, id=key, parts=[]))
    # 末日记录仅用于本机检查历史与首堂计划的衔接。使用临时编号，不发送个人标识。
    last = [dict(item, id=f"H{n}", parts=[]) for n, item in enumerate(previous, 1)
            if item["local_date"] == previous[-1]["local_date"]]
    return {"weeks": weeks, "activities": activities, "last_sessions": last, "timeline": timeline}


def read_plan_inputs(path: Path, *, focus: str | None = None, transaction=None) -> dict:
    """固定当前档案、账号、比赛和训练版本。返回本机校验指纹及分离的任务和运动员数据。"""
    with (_transaction(path) if transaction is None else nullcontext(transaction)) as db:
        row = db.execute("SELECT * FROM profile WHERE id=1").fetchone()
        zone = row["timezone"] if row else DEFAULT_TIMEZONE
        now = now_utc().astimezone(ZoneInfo(zone))
        today = now.date()
        guard = safety(db)
        if guard["safety_state"] != "clear":
            raise ValueError("训练建议已暂停。")
        records, versions = read_records(db)
        profile = ProfileData.model_validate_json(encode(dict(details(row), references=records)))
        profile.check_dates(today)
        goals = _goals(db)
        links = []
        task = _races(goals, now, focus, links)
        gaps = [item for group in profile.planning_gaps().values() for item in group]
        if not task:
            gaps.append("尚未结束的比赛目标")
        if gaps:
            raise ValueError("请先补充" + "、".join(gaps))
        account = db.execute("SELECT account_ref FROM coros_connection WHERE profile_id=1").fetchone()
        snapshots = current_snapshots(db, account[0]) if account else {}
        rows = load_rows(db, today-timedelta(days=83), today)
        coverage = read_coverage(db, zone, today - timedelta(days=83), today)
    task.update(today=today.isoformat(), timezone=zone, earliest=today.isoformat(),
                availability=profile.preferences.model_dump(mode="json", by_alias=True, exclude_none=True),
                default_afternoons=profile.preferences.default_afternoons())
    data = _history(list(reversed(rows)), today, coverage)
    task["last_recorded_date"] = rows[0]["local_date"] if rows else None
    data["athlete"] = _athlete(profile, today, snapshots)
    # 原始活动编号及账号只进入本地指纹。重新读取比对可拒绝中途修改导致的过期结果。
    stamp = digest([guard, row["version"], versions, goals, account[0] if account else None, task, data,
                    [[r["activity_id"], r["version"], r["supplement_version"]] for r in rows]])
    return dict(fingerprint=stamp, task=task, data=data, links=links, epoch=guard["epoch"])
