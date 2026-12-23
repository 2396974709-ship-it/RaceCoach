"""比赛目标的查询和事务写入。每次保存同时核对所属档案、版本、其他目标及重复提交。"""

from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from racecoach.domain.intake import IntakeError
from racecoach.domain.knowledge import EVENTS
from racecoach.domain.race_goals import UPCOMING, GoalForm, check_conflicts, prepare_goal
from racecoach.storage.database import Connection, ensure_local_profile
from racecoach.storage.intake import _receipt, _record_operation, _timezone, _transaction
from racecoach.storage.sync_jobs import digest, now_utc


def _goals(db: Connection) -> list[dict]:
    """只为当前计划覆盖的目标返回启用编号。保留退出记录，避免改期时丢失原编号。"""
    goals = {}
    for row in db.execute("""SELECT g.id AS goal_id,g.version,g.primary_event_m,link.revision_id AS active_revision_id,
            e.id,e.event_m,e.stage,e.local_date,e.local_start_time,e.seq_in_day,e.status,e.target_time_ms
        FROM race_goal g JOIN race_entry e ON e.goal_id=g.id
        JOIN profile p ON p.id=g.profile_id
        LEFT JOIN plan_revision_goal link ON link.revision_id=p.active_plan_revision_id AND link.goal_id=g.id
        WHERE g.profile_id=1 ORDER BY e.local_date,e.seq_in_day,g.id"""):
        entry = dict(row)
        goal = {k: entry.pop(k) for k in ("version", "primary_event_m", "active_revision_id")}
        goal["id"] = entry.pop("goal_id")
        goals.setdefault(goal["id"], dict(goal, entries=[]))["entries"].append(entry)
    return list(goals.values())


def list_goals(path: Path) -> dict:
    """同一快照下计算每个目标下一场比赛和日期重叠提醒，不自动推断晋级或完赛。"""
    with _transaction(path) as db:
        zone = _timezone(db)
        today = now_utc().astimezone(ZoneInfo(zone)).date().isoformat()
        goals = _goals(db)
    ranges = {}
    for goal in goals:
        dates = [e["local_date"] for e in goal["entries"] if e["status"] in UPCOMING]
        goal["next_date"] = dates[0] if dates else None
        if dates:
            ranges[goal["id"]] = (dates[0], dates[-1])
    for goal in goals:
        span = ranges.get(goal["id"])
        goal["overlap"] = bool(span and any(
            other != goal["id"] and start <= span[1] and end >= span[0]
            for other, (start, end) in ranges.items()))
    return {"today": today, "timezone": zone, "events": sorted(EVENTS), "goals": goals}


def _save_entries(db: Connection, goal_id: str, old: list[dict], rows: list[dict]) -> None:
    """按编号保存变化。调换日期或同日顺序时先腾出原位置，避免触发唯一键冲突。"""
    before = {row["id"]: row for row in old}
    changed = [r for r in rows if r != before.get(r["id"])]
    # 临时顺序高于所有原位置和新位置，仅本事务可见。已完成的轮次不会参与移动。
    last = max([len(rows)] + [r["seq_in_day"] for r in old])
    for i, row in enumerate(changed, 1):
        prior = before.get(row["id"])
        if prior and (prior["local_date"], prior["seq_in_day"]) != (row["local_date"], row["seq_in_day"]):
            db.execute("UPDATE race_entry SET seq_in_day=%s WHERE id=%s AND goal_id=%s",
                       (last + i, row["id"], goal_id))
    for row in changed:
        values = dict(row, goal_id=goal_id)
        if row["id"]:
            db.execute("""UPDATE race_entry SET event_m=%(event_m)s,stage=%(stage)s,
                local_date=%(local_date)s,local_start_time=%(local_start_time)s,seq_in_day=%(seq_in_day)s,
                status=%(status)s,target_time_ms=%(target_time_ms)s WHERE id=%(id)s AND goal_id=%(goal_id)s""", values)
        else:
            values["id"] = uuid4().hex
            db.execute("""INSERT INTO race_entry(id,goal_id,event_m,stage,local_date,local_start_time,
                seq_in_day,status,target_time_ms) VALUES (%(id)s,%(goal_id)s,%(event_m)s,%(stage)s,
                %(local_date)s,%(local_start_time)s,%(seq_in_day)s,%(status)s,%(target_time_ms)s)""", values)


def save_goal(path: Path, goal_id: str | None, form: GoalForm, key: str, request_id: str) -> dict:
    """新建时不传编号。所有变更与回执一起提交，写入失败则全部回滚。"""
    fingerprint = digest([goal_id, form.model_dump(mode="json")])
    scope = "profile:1/race-goals"
    with _transaction(path, write=True) as db:
        # 重试必须先找回上次结果，不能用已更新的版本误判旧请求。
        receipt = _receipt(db, scope, key, fingerprint)
        if receipt:
            return receipt
        goals = _goals(db)
        prior = next((g for g in goals if g["id"] == goal_id), None)
        if goal_id is not None and not prior:
            raise IntakeError("找不到该比赛目标，请刷新后重试。", "goal_not_found", 404)
        if (goal_id is None) != (form.version is None):
            raise IntakeError("新建目标无需版本，编辑时必须提交读取到的版本。")
        if prior and prior["version"] != form.version:
            raise IntakeError("比赛安排已更新，请重新读取后再修改。", "goal_changed", 409)
        primary, rows = prepare_goal(form, prior, now_utc().astimezone(ZoneInfo(_timezone(db))))
        check_conflicts(rows, [g for g in goals if g["id"] != goal_id])
        if not prior:
            ensure_local_profile(db)
            goal_id = uuid4().hex
            db.execute("INSERT INTO race_goal(id,profile_id,primary_event_m) VALUES(%s,1,%s)", (goal_id, primary))
        elif primary != prior["primary_event_m"]:
            db.execute("UPDATE race_goal SET primary_event_m=%s WHERE id=%s AND profile_id=1", (primary, goal_id))
        _save_entries(db, goal_id, prior["entries"] if prior else [], rows)
        # 触发器按实际变化递增版本，一次保存可能改动多场，不能假定只加 1。
        version = db.execute("SELECT version FROM race_goal WHERE id=%s AND profile_id=1", (goal_id,)).fetchone()[0]
        return _record_operation(db, scope, key, fingerprint, request_id, "race_goal_save",
                                 {"id": goal_id, "version": version})
