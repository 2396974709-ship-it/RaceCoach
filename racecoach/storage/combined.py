"""组合训练的归属、版本快照及确认事务。高驰原始活动始终独立保留。"""

import json
from racecoach.storage.database import Connection, Row
from pathlib import Path

from racecoach.domain.activity_period import display_period, display_starts
from racecoach.domain.combined import CombinedForm, summarize
from racecoach.domain.intake import IntakeError, preferred_laps, source_lap_groups
from racecoach.storage.activity_list import day_timeline
from racecoach.storage.intake import (
    _check_version, _confirm, _coros_source, _latest, _receipt, _record_operation, _transaction,
)
from racecoach.storage.sync_jobs import digest


def _account(db: Connection) -> str:
    """归课只使用当前连接的高驰账号，避免跨账号引用和泄露。"""
    row = db.execute("SELECT account_ref FROM coros_connection WHERE profile_id=1").fetchone()
    if row is None:
        raise IntakeError("请先连接高驰账号。", "coros_not_connected", 409)
    return row[0]


def _combined(db: Connection, training_id: str, account: str) -> Row | None:
    """校验组合训练归属。新编号返回空，已有编号只能由当前账号编辑。"""
    owner = db.execute("SELECT profile_id,source,account_ref FROM activity WHERE id=%s", (training_id,)).fetchone()
    if owner is None:
        return None
    if tuple(owner) != (1, "combined", account):
        raise IntakeError("当前账号下找不到这堂组合训练。", "activity_not_found", 404)
    return _latest(db, training_id, "manual")


def _supplement_data(row: Row | None) -> dict | None:
    """只读原活动已有的补充明细，空版本或已清空版本无需提醒。"""
    data = json.loads(row["data_json"]) if row else {}
    if not data.get("has_details"):
        return None
    return {key: data.get(key) for key in ("sprint_groups", "strength_sets", "technique_blocks",
                                           "conditioning_blocks", "rpe", "session_duration_ms")}


def _source(db: Connection, activity_id: str) -> dict:
    """读取一条来源活动的可选方案、起止时间及已保存单条补录。"""
    row = _coros_source(db, activity_id)
    supplement = _latest(db, activity_id, "supplement")
    info = json.loads(row["data_json"])
    preferred = preferred_laps(info, row["distance_m"])
    groups = source_lap_groups(info)
    parent = db.execute("SELECT training_id FROM training_activity WHERE source_activity_id=%s", (activity_id,)).fetchone()
    parts_basis = digest([row[key] for key in ("timezone", "local_date", "distance_m", "duration_ms")]
                         + [info.get("kind"), [[tuple(lap.get(key) for key in
                             ("segment_id", "distance_m", "duration_ms", "phase")) for lap in group] for group in groups]])
    return {"activity_id": activity_id, "source_version": row["version"],
            "supplement_version": supplement["version"] if supplement else None, "supplement": _supplement_data(supplement),
            "supplement_source_version": supplement["base_version"] if supplement else None,
            "kind": info.get("kind", "other"), "sport_name": info.get("sport_name"),
            **{key: row[key] for key in ("timezone", "local_date", "starts_at", "ends_at", "distance_m", "duration_ms")},
            "metrics": {key: info.get(key) for key in ("average_heart_rate_bpm", "max_heart_rate_bpm",
                        "average_cadence", "elevation_gain_m", "average_power_w", "coros_training_load")},
            "lap_groups": groups, "preferred_lap_group": preferred[0]["segment_id"] if preferred else None,
            "parts_basis": parts_basis, "basis": digest([parts_basis, row["starts_at"], row["ends_at"]]),
            "training_id": parent[0] if parent else None}


def _source_snapshot(source: dict) -> dict:
    """记录本次确认用到的来源字段和版本。历史回看不依赖后续高驰更新。"""
    return {key: value for key, value in source.items() if key not in {"training_id", "lap_groups"}}


def _require_same_day(sources: list[dict]) -> None:
    """归课以已保存的当地活动日期为准。"""
    if len({source["local_date"] for source in sources}) > 1:
        raise IntakeError("归课只接受同一天的高驰活动，请回到当天的记录重新选择。", "training_date_mismatch")


def _require_same_period(db: Connection, account: str, sources: list[dict]) -> None:
    """核对新归课对应的可见时段。已成课的原成员都对应同一张训练卡。"""
    visible_ids = {source["training_id"] or source["activity_id"] for source in sources}
    if len(visible_ids) < 2:
        return
    starts = display_starts(day_timeline(db, account, sources[0]["local_date"]))
    if not visible_ids <= starts.keys() or len({display_period(*starts[key]) for key in visible_ids}) != 1:
        raise IntakeError("归课只接受同一显示时段的活动，请回到列表重新选择。", "training_period_mismatch", 409)


def _resolve_form(db: Connection, account: str, training_id: str, form: CombinedForm,
                  current: Row | None) -> tuple[list[dict], dict]:
    """在固定的数据库视图中核对完整表单。预览与正式保存复用同一套规则。"""
    if current and json.loads(current["data_json"]).get("deleted"):
        raise IntakeError("这堂训练已解除归课。", "activity_not_found", 404)
    _check_version(current, form.version)
    ids = [member.activity_id for member in form.sources]
    if len(set(ids)) != len(ids):
        raise IntakeError("同一条高驰活动只能选一次。")
    sources = [_source(db, activity_id) for activity_id in ids]
    _require_same_day(sources)
    for member, source in zip(form.sources, sources):
        if source["training_id"] not in {None, training_id}:
            raise IntakeError("有活动已被归入另一堂训练，请重新选择。", "activity_already_grouped", 409)
        if (member.source_version, member.supplement_version) != (source["source_version"], source["supplement_version"]):
            raise IntakeError("高驰活动或补录已变化，请重新打开核对。", "source_version_conflict", 409)
    _require_same_period(db, account, sources)
    data = summarize(form, sources)
    # 预览与保存都用当前来源版本已确认的动作。原课评分和短跑自评保留在来源历史里。
    for field in ("strength_sets", "technique_blocks", "conditioning_blocks"):
        data[field] = [{**block, "source_activity_id": source["activity_id"]} for source in sources
                       if source["supplement"] and source["supplement_source_version"] == source["source_version"]
                       for block in source["supplement"].get(field) or []]
    return sources, data


class CombinedStorage:
    """对同一账号的活动做整课确认、编辑和解除归课。"""

    def __init__(self, db_path: Path):
        """使用同一个本地 MySQL 文件和原子确认流程。"""
        self.db_path = db_path

    def sources(self, ids: list[str]) -> list[dict]:
        """在同一读事务内返回当天同一时段、仍可选择的活动。"""
        with _transaction(self.db_path) as db:
            account = _account(db)
            sources = [_source(db, activity_id) for activity_id in ids]
            _require_same_day(sources)
            if any(source["training_id"] for source in sources):
                raise IntakeError("有活动已被归入另一堂训练，请重新选择。", "activity_already_grouped", 409)
            _require_same_period(db, account, sources)
            return sources

    def read(self, training_id: str) -> dict:
        """返回已确认版本、当前来源和历史结果。被解除的组合不再显示。"""
        with _transaction(self.db_path) as db:
            row = _combined(db, training_id, _account(db))
            data = json.loads(row["data_json"]) if row else {}
            if not data or data.get("deleted"):
                raise IntakeError("找不到这堂组合训练。", "activity_not_found", 404)
            sources = []
            missing = []
            for member in data["form"]["sources"]:
                try:
                    sources.append(_source(db, member["activity_id"]))
                except IntakeError as error:
                    if error.status != 404:
                        raise
                    missing.append(member["activity_id"])
            return {"id": training_id, "version": row["version"], "local_date": row["local_date"],
                    "data": data, "sources": sources, "missing_sources": missing}

    def preview(self, training_id: str, form: CombinedForm) -> dict:
        """只读核对训练合计与逐趟用值，供保存前预览。"""
        with _transaction(self.db_path) as db:
            account = _account(db)
            current = _combined(db, training_id, account)
            return _resolve_form(db, account, training_id, form, current)[1]

    def save(self, training_id: str, form: CombinedForm, key: str, request_id: str) -> dict:
        """一次保存整堂训练和当前归课关系。来源变化、抢占或写入失败时整笔回滚。"""
        fingerprint = digest(form.model_dump())
        with _transaction(self.db_path, write=True) as db:
            account = _account(db)
            current = _combined(db, training_id, account)
            scope = f"profile:1/combined_save/{account}/{training_id}"
            replay = _receipt(db, scope, key, fingerprint)
            if replay is not None:
                return replay
            sources, data = _resolve_form(db, account, training_id, form, current)
            data["source_snapshots"] = [_source_snapshot(source) for source in sources]
            if current is None:
                db.execute("INSERT INTO activity(id,profile_id,source,account_ref) VALUES (%s,1,'combined',%s)",
                           (training_id, account))
            start, end = sources[0], sources[-1]
            result = _confirm(db, training_id, "manual", timezone=start["timezone"], day=start["local_date"], data=data,
                              duration=data["session_duration_ms"], distance=data["running_distance_m"]
                              if data["running_distance_complete"] else None,
                              starts_at=start["starts_at"], ends_at=end["ends_at"])
            # 当前映射由唯一键保护。历史版本保留当时的顺序及原始来源，不级联改写。
            db.execute("DELETE FROM training_activity WHERE training_id=%s", (training_id,))
            db.executemany("""INSERT INTO training_activity(source_activity_id,source_version,training_id,position)
                               VALUES (%s,%s,%s,%s)""", [(member.activity_id, member.source_version, training_id, index)
                                                     for index, member in enumerate(form.sources)])
            return _record_operation(db, scope, key, fingerprint, request_id, "combined_save", result)

    def dissolve(self, training_id: str, version: int, key: str, request_id: str) -> dict:
        """解除当前归课，原活动和它们单独的补录重新显示，历史版本保留。"""
        fingerprint = digest(version)
        with _transaction(self.db_path, write=True) as db:
            account = _account(db)
            current = _combined(db, training_id, account)
            scope = f"profile:1/combined_delete/{account}/{training_id}"
            replay = _receipt(db, scope, key, fingerprint)
            if replay is not None:
                return replay
            if current is None or json.loads(current["data_json"]).get("deleted"):
                raise IntakeError("找不到这堂组合训练。", "activity_not_found", 404)
            _check_version(current, version)
            result = _confirm(db, training_id, "manual", timezone=current["timezone"], day=current["local_date"],
                              data={"schema_version": 1, "deleted": True})
            db.execute("DELETE FROM training_activity WHERE training_id=%s", (training_id,))
            return _record_operation(db, scope, key, fingerprint, request_id, "combined_delete", result)
