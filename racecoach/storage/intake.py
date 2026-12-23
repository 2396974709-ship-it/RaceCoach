"""读取已确认的手工训练和高驰补充，并在同一个 MySQL 事务内提交变更。"""

import json
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from racecoach.domain.intake import (
    DISTANCE_SPORTS, DraftForm, IntakeError, ManualForm, SupplementForm, chosen_laps, preferred_laps, rebase_draft,
    revision_data, same_source_session, source_lap_groups,
)
from racecoach.storage.activity_list import VISIBLE_ACTIVITIES_FROM, list_activities
from racecoach.storage.database import Connection, Row, DEFAULT_TIMEZONE, connect, ensure_local_profile
from racecoach.storage.sync_jobs import digest, encode, now_utc, stamp


@contextmanager
def _transaction(path: Path, *, write: bool = False):
    """读取固定的一版数据。写入先取得写锁，同步写入也遵循这把锁，异常时全部回滚。"""
    with connect(path) as db:
        if write:
            db.begin_write()
        else:
            db.begin()
        yield db


def _timezone(db: Connection) -> str:
    """从本机档案取训练日期使用的时区。档案尚未创建时采用项目默认值。"""
    row = db.execute("SELECT timezone FROM profile WHERE id=1").fetchone()
    return row[0] if row else DEFAULT_TIMEZONE


def _latest(db: Connection, activity_id: str, kind: str) -> Row | None:
    """读取对应类别的最近正式版本，待确认记录始终不参加后续计算和显示。"""
    return db.execute("""
        SELECT * FROM confirmed_activity_revision WHERE activity_id=%s AND kind=%s
        ORDER BY version DESC LIMIT 1
    """, (activity_id, kind)).fetchone()


def _coros_source(db: Connection, activity_id: str) -> Row:
    """只允许访问当前已绑定账号的原始活动，同时排除被合并的重复记录。"""
    allowed = db.execute("""
        SELECT 1 FROM activity a JOIN coros_connection c
          ON c.profile_id=a.profile_id AND c.account_ref=a.account_ref
        WHERE a.id=%s AND a.profile_id=1 AND a.source='coros' AND a.merged_into_activity_id IS NULL
    """, (activity_id,)).fetchone()
    row = _latest(db, activity_id, "source") if allowed else None
    if row is None:
        raise IntakeError("当前高驰账号下找不到这堂活动，请刷新训练记录。", "activity_not_found", 404)
    return row


def _manual_activity(db: Connection, activity_id: str) -> Row | None:
    """读取手工训练，拒绝把已有高驰记录或已合并的训练当作新手工记录。"""
    owner = db.execute("SELECT profile_id,source,merged_into_activity_id FROM activity WHERE id=%s",
                       (activity_id,)).fetchone()
    if owner is None:
        return None
    if tuple(owner) != (1, "manual", None):
        raise IntakeError("找不到这堂手动训练。", "activity_not_found", 404)
    return _latest(db, activity_id, "manual")


def _check_version(latest: Row | None, expected: int | None) -> None:
    """在锁内比较用户看到的版本，另一个页面的保存成功后不得被旧表单覆盖。"""
    if expected != (latest["version"] if latest else None):
        raise IntakeError("训练详情已被更新，请重新打开记录后再保存。", "training_version_conflict", 409)


def _receipt(db: Connection, scope: str, key: str, fingerprint: str) -> dict | None:
    """超时或重复点击时用提交编号找回首次结果。同编号改内容属于冲突。"""
    previous = db.execute("SELECT request_hash,result_json FROM operation WHERE scope=%s AND operation_key=%s",
                          (scope, key)).fetchone()
    if previous is None:
        return None
    if previous["request_hash"] != fingerprint:
        raise IntakeError("这次提交编号已用于其他内容，请重新预览后再保存。", "idempotency_conflict", 409)
    return json.loads(previous["result_json"])


def _record_operation(db: Connection, scope: str, key: str, fingerprint: str, request_id: str,
                      action: str, result: dict) -> dict:
    """保存最少的提交回执，与训练、档案或比赛目标修改写入同一事务，方便响应丢失后重试。"""
    db.execute("""
        INSERT INTO operation(scope,operation_key,profile_id,request_id,action,resource_id,
            request_hash,created_at,result_json) VALUES (%s,%s,1,%s,%s,%s,%s,%s,%s)
    """, (scope, key, request_id, action, result["id"], fingerprint, stamp(now_utc()), encode(result)))
    return result


def _confirm(db: Connection, activity_id: str, kind: str, *, timezone: str, day: str,
             data: dict, base_version: int | None = None, duration: int | None = None,
             distance: int | None = None, starts_at: str | None = None, ends_at: str | None = None) -> dict:
    """把用户已在页面核对的内容登记为草稿，写入新版本，然后关联确认结果。"""
    version = db.execute("SELECT COALESCE(MAX(version),0)+1 FROM activity_revision WHERE activity_id=%s",
                         (activity_id,)).fetchone()[0]
    draft_id = uuid4().hex
    db.execute("""INSERT INTO intake_draft(id,profile_id,version,state,expires_at,data_json)
                  VALUES (%s,1,1,'open',%s,%s)""", (
        draft_id, stamp(now_utc() + timedelta(days=30)), encode({"schema_version": 1, "kind": kind,
            "activity_id": activity_id, "base_version": base_version, "draft": data.get("draft")}),
    ))
    # 补充版本的距离、时长和开始时刻只读高驰来源。用户填的时长在 data_json 单列。
    db.execute("""
        INSERT INTO activity_revision(activity_id,version,kind,base_version,timezone,local_date,
              duration_ms,distance_m,content_hash,data_json,starts_at,ends_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """, (activity_id, version, kind, base_version, timezone, day, duration, distance,
          digest([day, duration, distance, data, starts_at, ends_at]), encode(data), starts_at, ends_at))
    db.execute("""
        UPDATE intake_draft SET version=2,state='confirmed',activity_id=%s,confirmed_revision=%s WHERE id=%s
    """, (activity_id, version, draft_id))
    return {"id": activity_id, "version": version}


def _manual_row(row: Row) -> dict:
    """还原前端编辑手工记录需要的版本、基本信息和表单字段。"""
    data = json.loads(row["data_json"])
    return {"id": row["activity_id"], "version": row["version"], "draft": data["draft"],
            "basics": {"day": row["local_date"], "kind": data["kind"], "distance": row["distance_m"]}}


class IntakeStorage:
    """按本机档案处理手工训练与补充。写入活动、草稿和回执时保持原子性。"""

    def __init__(self, db_path: Path):
        """使用与高驰同步相同的 MySQL 文件。"""
        self.db_path = db_path

    def list_training_days(self, offset: int, limit: int, *, kind: str | None, days: int | None) -> dict:
        """按有训练的日期分页。账号、档案时区和两类训练在同一读事务内核对。"""
        with _transaction(self.db_path) as db:
            timezone = _timezone(db)
            zone = ZoneInfo(timezone)
            account = db.execute("SELECT account_ref FROM coros_connection WHERE profile_id=1").fetchone()
            start = end = None
            if days is not None:
                end = now_utc().astimezone(zone).date()
                start = end - timedelta(days=days - 1)
            page = list_activities(db, account[0] if account else None, offset, limit,
                                   kind=kind, start_date=start, end_date=end, by_day=True, include_manual=True)
            return {**page, "timezone": timezone}

    def list_manual(self, offset: int, limit: int) -> dict:
        """查询一页手动记录和档案所在时区。只展示最近版本仍有效的训练。"""
        with _transaction(self.db_path) as db:
            timezone = _timezone(db)
            ZoneInfo(timezone)
            rows = db.execute(f"""
                SELECT r.* {VISIBLE_ACTIVITIES_FROM}
                ORDER BY r.local_date DESC, a.id DESC LIMIT %(limit)s OFFSET %(offset)s
            """, {"account": None, "include_manual": True, "limit": limit + 1, "offset": offset}).fetchall()
        return {"trainings": [_manual_row(row) for row in rows[:limit]], "timezone": timezone,
                "next_offset": offset + limit if len(rows) > limit else None}

    def read_manual(self, activity_id: str) -> dict:
        """读取仍有效的手动训练详情，列表只需传编号即可重新打开编辑。"""
        with _transaction(self.db_path) as db:
            row = _manual_activity(db, activity_id)
            if row is None or json.loads(row["data_json"]).get("deleted"):
                raise IntakeError("找不到这堂手动训练。", "activity_not_found", 404)
            return _manual_row(row)

    def save_manual(self, activity_id: str, form: ManualForm, key: str, request_id: str) -> dict:
        """新增或修订手工记录。相同内容的重试返回原回执，手工记录不依赖高驰连接。"""
        scope, fingerprint = f"profile:1/manual_save/{activity_id}", digest(form.model_dump())
        data = revision_data(form.draft, [])
        basics = form.basics
        if basics.distance is not None and basics.kind not in DISTANCE_SPORTS:
            raise IntakeError("这类训练请按动作或用时记录，距离留空。")
        data["kind"] = basics.kind
        if basics.kind == "run" and basics.distance is not None:
            data["distance_scope"] = "running_without_warmup_cooldown"
        with _transaction(self.db_path, write=True) as db:
            latest = _manual_activity(db, activity_id)
            replay = _receipt(db, scope, key, fingerprint)
            if replay is not None:
                return replay
            if latest and json.loads(latest["data_json"]).get("deleted"):
                raise IntakeError("这堂手工训练已删除，请刷新训练记录。", "activity_not_found", 404)
            _check_version(latest, form.version)
            ensure_local_profile(db)
            # 编辑旧课保留它记录当天的时区，避免档案时区后来改变导致日期口径被改写。
            timezone = latest["timezone"] if latest else _timezone(db)
            if basics.day > now_utc().astimezone(ZoneInfo(timezone)).date().isoformat():
                raise IntakeError("请选择今天或更早的训练日期。")
            if latest is None:
                db.execute("INSERT INTO activity(id,profile_id,source) VALUES (%s,1,'manual')", (activity_id,))
            result = _confirm(db, activity_id, "manual", timezone=timezone, day=basics.day, data=data,
                              duration=data["session_duration_ms"], distance=basics.distance)
            return _record_operation(db, scope, key, fingerprint, request_id, "manual_save", result)

    def delete_manual(self, activity_id: str, version: int, key: str, request_id: str) -> dict:
        """保存删除版本，历史仍可追溯。重发删除请求或并发编辑均按版本处理。"""
        scope, fingerprint = f"profile:1/manual_delete/{activity_id}", digest(version)
        with _transaction(self.db_path, write=True) as db:
            latest = _manual_activity(db, activity_id)
            replay = _receipt(db, scope, key, fingerprint)
            if replay is not None:
                return replay
            if latest is None or json.loads(latest["data_json"]).get("deleted"):
                raise IntakeError("找不到这堂手动训练。", "activity_not_found", 404)
            _check_version(latest, version)
            result = _confirm(db, activity_id, "manual", timezone=latest["timezone"], day=latest["local_date"],
                              data={"schema_version": 1, "deleted": True})
            return _record_operation(db, scope, key, fingerprint, request_id, "manual_delete", result)

    def get_supplement(self, activity_id: str) -> dict:
        """读取高驰最新分圈和仍适用的详情。来源更新后无法对上的项目提示重填。"""
        with _transaction(self.db_path) as db:
            source = _coros_source(db, activity_id)
            current = _latest(db, activity_id, "supplement")
            data = json.loads(source["data_json"])
            laps = preferred_laps(data, source["distance_m"])
            lap_groups = source_lap_groups(data)
            draft, needs_review = None, False
            if current:
                saved = DraftForm.model_validate(json.loads(current["data_json"])["draft"])
                draft = saved
                if current["base_version"] != source["version"]:
                    previous = db.execute("SELECT * FROM activity_revision WHERE activity_id=%s AND version=%s",
                                          (activity_id, current["base_version"])).fetchone()
                    old_data = json.loads(previous["data_json"])
                    # 活动编号相同也可能改过距离、时间或分圈。只复制仍能确认范围的部分。
                    same_session = same_source_session(dict(previous), dict(source), previous_kind=old_data.get("kind"),
                                                       current_kind=data.get("kind"))
                    selected = chosen_laps(data, source["distance_m"], saved.lapGroup)
                    draft = rebase_draft(saved, chosen_laps(old_data, previous["distance_m"], saved.lapGroup), selected,
                                        same_session=same_session,
                                        same_distance=previous["distance_m"] == source["distance_m"],
                                        same_duration=previous["duration_ms"] == source["duration_ms"])
                    if not selected:
                        draft.lapGroup = None
                    needs_review = (len(draft.entries), len(draft.rest), draft.rpe, draft.minutes, draft.seconds,
                                    draft.strengthGoal) != (len(saved.entries), len(saved.rest), saved.rpe,
                                    saved.minutes, saved.seconds, saved.strengthGoal)
            return {"source_version": source["version"], "version": current["version"] if current else None,
                    "segments": laps, "lap_groups": lap_groups, "draft": draft.model_dump() if draft is not None else None,
                    "needs_review": needs_review, "local_date": source["local_date"], "kind": data.get("kind", "other"),
                    "training_id": self._linked_training(db, activity_id)}

    @staticmethod
    def _linked_training(db: Connection, activity_id: str) -> str | None:
        """已归课的来源通过组合入口编辑，单条补录仅供历史查看。"""
        row = db.execute("SELECT training_id FROM training_activity WHERE source_activity_id=%s", (activity_id,)).fetchone()
        return row[0] if row else None

    def save_supplement(self, activity_id: str, form: SupplementForm, key: str, request_id: str) -> dict:
        """给当前高驰活动追加补充版本。核对归属和两套版本，再从来源分圈重算工作段。"""
        scope, fingerprint = f"profile:1/supplement_save/{activity_id}", digest(form.model_dump())
        with _transaction(self.db_path, write=True) as db:
            source = _coros_source(db, activity_id)
            replay = _receipt(db, scope, key, fingerprint)
            if replay is not None:
                return replay
            if self._linked_training(db, activity_id):
                raise IntakeError("该活动已归入一堂训练，请打开整堂训练编辑。", "activity_already_grouped", 409)
            if form.source_version != source["version"]:
                raise IntakeError("高驰活动已更新，请重新打开详情后核对分圈。", "source_version_conflict", 409)
            latest = _latest(db, activity_id, "supplement")
            _check_version(latest, form.version)
            laps = chosen_laps(json.loads(source["data_json"]), source["distance_m"], form.draft.lapGroup)
            if form.draft.lapGroup and not laps:
                raise IntakeError("所选分圈已变化，请重新选择。", "source_version_conflict", 409)
            data = revision_data(form.draft, laps, allow_empty=latest is not None)
            manual = [group for group in data["sprint_groups"] if group["source"] == "manual"]
            reps = sum(group["reps"] for group in manual)
            if reps > 1 and not form.draft.multiSprintConfirmed:
                raise IntakeError("请先确认这条活动本身包含多趟。若手表分别保存，请使用多条活动归课。")
            running_time = sum(group["reps"] * (group["duration_ms_per_rep"] or 0) for group in manual)
            if source["duration_ms"] and running_time > source["duration_ms"] + 1000:
                raise IntakeError("补录的跑动用时已超过这条活动。分开保存的几趟请选择多条活动归课。")
            result = _confirm(db, activity_id, "supplement", timezone=source["timezone"], day=source["local_date"],
                              data=data, base_version=source["version"])
            return _record_operation(db, scope, key, fingerprint, request_id, "supplement_save", result)
