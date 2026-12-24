"""读取本机运动员档案并按版本提交修改。高驰资料和安全状态由原业务管理。"""

import json
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

import pymysql

from racecoach.domain.intake import IntakeError
from racecoach.domain.profile import check_stage_duration
from racecoach.domain.profile import AEROBIC, SHORT, SPECIAL, ProfileData, ProfileUpdate, ReferenceChange, coros_suggestions, results
from racecoach.storage.database import DEFAULT_TIMEZONE, Connection, Row, ensure_local_profile
from racecoach.storage.intake import _receipt, _record_operation, _transaction
from racecoach.storage.profile_rows import details, read_records, write_details, write_record
from racecoach.storage.sync_jobs import digest, encode, now_utc


def _details_token(row: Row | None) -> str:
    """核对成绩以外的档案内容。另一个窗口只改成绩时，基本信息仍可安全提交。"""
    # 首次新增成绩会创建空档案，它与尚未建档时的默认信息一致。
    return digest([details(row), row["timezone"] if row else DEFAULT_TIMEZONE,
                   row["safety_epoch"] if row else 0, row["coros_profile_json"] if row else None])


def read_profile(path: Path) -> dict:
    """空库读取不建档。仅当前绑定的高驰快照能提供个人信息建议。"""
    with _transaction(path) as db:
        row = db.execute("""SELECT p.*,c.account_ref
            FROM profile p LEFT JOIN coros_connection c ON c.profile_id=p.id WHERE p.id=1""").fetchone()
        records, versions = read_records(db)
        # 已完赛或退赛的项目不再影响专项筛选。存在多个目标时让用户自行选择。
        goals = db.execute("""SELECT g.id,g.primary_event_m,e.event_m FROM race_goal g
            JOIN race_entry e ON g.id=e.goal_id WHERE g.profile_id=1 AND e.status IN ('scheduled','pending_qualification')
            ORDER BY e.local_date,e.seq_in_day""").fetchall()
    events = []
    if len({g["id"] for g in goals}) == 1:
        events = list(dict.fromkeys(g["event_m"] for g in goals))
        events.sort(key=lambda m: m != goals[0]["primary_event_m"])
    zone = row["timezone"] if row else DEFAULT_TIMEZONE
    today = now_utc().astimezone(ZoneInfo(zone)).date()
    snapshot = json.loads(row["coros_profile_json"] or "{}") if row else {}
    suggestions = {}
    if isinstance(snapshot, dict) and row and row["account_ref"] and row["account_ref"] == snapshot.get("account_ref"):
        suggestions = coros_suggestions(snapshot.get("data") or {}, today)
    profile = ProfileData.model_validate_json(encode(dict(details(row), references=records)))
    return {"version": row["version"] if row else 0, "timezone": zone, "today": today.isoformat(),
            "details_token": _details_token(row), "reference_versions": versions,
            "data": profile.model_dump(mode="json", by_alias=True), "suggestions": suggestions,
            "results": results(profile.references), "events": events, "planning_gaps": profile.planning_gaps(),
            "default_afternoons": profile.preferences.default_afternoons(),
            "distances": {"short": SHORT, "special": SPECIAL, "aerobic": AEROBIC}}


def _save_one(db: Connection, change: ReferenceChange, current: dict, today: date) -> None:
    """在同一写锁内核对目标行的版本，更新前只读该条记录及必要的档案字段。"""
    key = str(change.id)
    old = db.execute("SELECT type,version FROM athlete_reference WHERE profile_id=1 AND id=%s",
                     (key,)).fetchone()
    if (old["version"] if old else 0) != change.version:
        raise IntakeError("这条成绩已被修改或删除，请重新读取。", "reference_changed", 409)
    if change.record is None:
        db.execute("DELETE FROM athlete_reference WHERE profile_id=1 AND id=%s", (key,))
        return
    if old and old["type"] != change.record.type:
        raise IntakeError("不能在跑步成绩和力量记录之间转换。")
    if not old and db.execute("SELECT COUNT(*) FROM athlete_reference WHERE profile_id=1").fetchone()[0] >= 1000:
        raise IntakeError("成绩记录已达 1000 条，请先整理旧记录。")
    data = ProfileData.model_validate_json(encode(current))
    data.references.append(change.record)
    data.check_dates(today)
    try:
        write_record(db, change.record, update=bool(old))
    except pymysql.IntegrityError as exc:
        if exc.args[0] != 1062:
            raise
        raise IntakeError("已经保存过完全相同的记录。") from None


def _replace_records(db: Connection, data: ProfileData) -> None:
    """兼容旧页面整栏提交。仅替换内容有变的记录，未编辑的行和版本保持不动。"""
    saved, _ = read_records(db)
    before = {r["id"]: r for r in saved}
    after = {str(r.id): r for r in data.references}
    for key in before.keys() - after.keys():
        db.execute("DELETE FROM athlete_reference WHERE profile_id=1 AND id=%s", (key,))
    changed = [item for key, item in after.items() if item.model_dump(mode="json") != before.get(key)]
    # 旧页面一次可能交换两条成绩的数值。事务内先释放旧哈希，避免中途误判重复。
    for item in changed:
        key = str(item.id)
        if key in before:
            if before[key]["type"] != item.type:
                raise IntakeError("不能在跑步成绩和力量记录之间转换。")
            db.execute("UPDATE athlete_reference SET content_hash=id WHERE profile_id=1 AND id=%s", (key,))
    for item in changed:
        write_record(db, item, update=str(item.id) in before)


def save_profile(path: Path, form: ProfileUpdate, key: str, request_id: str) -> dict:
    """更新档案或一条成绩。提交回执与实际变更同事务，网络重试不重复写入。"""
    scope = "profile:1/edit"
    changes = form.model_dump(mode="json", by_alias=True, include=form.model_fields_set & ProfileData.model_fields.keys())
    # 区分旧页面未传字段和用户主动清空，重试时也按实际提交内容去重。
    if "training" in changes:
        for field in ("recent_stage", "stage_duration"):
            if field not in form.training.model_fields_set:
                changes["training"].pop(field)
    change = form.reference_change
    if not changes and not change:
        raise IntakeError("请提交需要保存的档案栏目。")
    payload = change.model_dump(mode="json") if change else changes
    fingerprint = digest([form.base_revision_id, payload])
    with _transaction(path, write=True) as db:
        receipt = _receipt(db, scope, key, fingerprint)
        if receipt:
            return receipt
        row = db.execute("SELECT * FROM profile WHERE id=1").fetchone()
        version = row["version"] if row else 0
        today = now_utc().astimezone(ZoneInfo(row["timezone"] if row else DEFAULT_TIMEZONE)).date()
        current = details(row)
        if not row:
            ensure_local_profile(db)
        if change:
            _save_one(db, change, current, today)
        else:
            # 旧客户端整栏替换必须匹配全局版本，不能覆盖并发添加的成绩。
            unchanged = "references" not in changes and form.details_token == _details_token(row)
            if version != form.base_revision_id and not (form.base_revision_id < version and unchanged):
                raise IntakeError("档案已更新，请重新读取后再编辑。", "profile_changed", 409)
            # 旧客户端可能没有传阶段字段，按实际将要写入的组合校验。
            updated = current | changes
            if "training" in changes:
                updated["training"] = current["training"] | changes["training"]
            merged = ProfileData.model_validate_json(encode(updated))
            merged.check_dates(today)
            if "training" in changes:
                check_stage_duration(merged.training, today)
            if "references" in changes:
                _replace_records(db, merged)
            # 修改出生年份时只检查最早一条成绩，避免读取或重写整个成绩列表。
            if "personal" in changes and merged.personal.birth_year:
                first = db.execute("SELECT MIN(measured_on) FROM athlete_reference WHERE profile_id=1").fetchone()[0]
                if first and int(first[:4]) < merged.personal.birth_year:
                    raise IntakeError("出生年份不能晚于已有成绩的日期。")
            if changes.keys() - {"references"}:
                write_details(db, merged)
                # 老客户端没有阶段字段，不应在编辑其他档案时清空它们。
                if "training" in changes:
                    db.execute("UPDATE profile SET recent_stage=%s, stage_duration=%s WHERE id=1",
                               tuple(changes["training"].get(k, current["training"][k])
                                     for k in ("recent_stage", "stage_duration")))
        result = {"id": "1", "version": version + 1}
        db.execute("UPDATE profile SET version=%s WHERE id=1", (result["version"],))
        return _record_operation(db, scope, key, fingerprint, request_id, "profile_save", result)
