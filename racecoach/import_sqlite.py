"""一次性迁移 RaceCoach v2 旧库。运行中的业务只连接 MySQL，不依赖旧库。"""

import argparse
import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from racecoach.storage.profile_rows import copy_legacy_profile
from racecoach.storage.database import V3_TABLES, DEFAULT_CONFIG, Connection, connect, migrate

# 父记录先于子记录。课表模块尚未上线，若出现非空的历史计划必须另行验证审批顺序。
TABLES = (
    "profile", "coros_connection", "sync_state", "coros_fitness_snapshot", "activity", "activity_revision",
    "intake_draft", "training_activity", "training_week_coverage", "knowledge_document", "knowledge_chunk",
    "knowledge_fts", "rule", "job", "operation", "race_goal", "race_entry", "plan_revision", "planned_session",
    "session_execution", "load_review",
)


def _snapshot(source: Path) -> dict:
    """只读一致快照，包含已提交的 WAL 内容。拒绝其他项目、未完成任务和损坏的旧库。"""
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        if (db.execute("PRAGMA application_id").fetchone()[0] != int.from_bytes(b"RCRL", "big")
                or db.execute("PRAGMA user_version").fetchone()[0] != 2
                or db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                or db.execute("PRAGMA foreign_key_check").fetchone()):
            raise ValueError("源文件不是完整的 RaceCoach v2 数据库。")
        if db.execute("SELECT 1 FROM job WHERE state IN ('queued','running')").fetchone():
            raise ValueError("请先等待任务结束，再停止旧服务并迁移。")
        if db.execute("SELECT 1 FROM race_goal").fetchone():
            raise ValueError("发现超出当前已上线功能的历史备赛计划，已停止，未写入任何数据。")
        result = {}
        for name in TABLES:
            # 原插入顺序用于保留采集时刻完全相同的快照的先后次序。
            rows = db.execute(f"SELECT * FROM {name} ORDER BY rowid")
            columns = [column[0] for column in rows.description]
            if not all(re.fullmatch("[a-z_]+", col) for col in columns):
                raise ValueError("旧版字段名称无效。")
            result[name] = (columns, rows.fetchall())
        return result


def _copy_rows(db: Connection, name: str, columns: list[str], rows: list[tuple]) -> None:
    """按原字段名写入，不依赖两个引擎的物理列顺序。触发器和外键始终生效。"""
    if name == "profile":
        # SQLite v2 仍是六列旧档案，转换和其余业务表导入同成同败。
        for row in rows:
            old = dict(zip(columns, row))
            raw = json.loads(old.pop("data_json"))
            db.execute("""INSERT INTO profile(id,version,timezone,safety_state,safety_epoch)
                       VALUES (%(id)s,%(version)s,%(timezone)s,%(safety_state)s,%(safety_epoch)s)""", old)
            copy_legacy_profile(db, raw)
        return
    # v2 不支持带比赛目标迁移。空表无需再查询 v6 已移除的旧字段。
    if not rows:
        return
    fields = ",".join(columns)
    insert = f"INSERT INTO {name} ({fields}) VALUES ({','.join(['%s'] * len(columns))})"
    if name == "intake_draft":
        for row in rows:
            draft = dict(zip(columns, row))
            if draft["state"] == "open":
                db.execute(insert, row)
                continue
            # 复现先建草稿再确认的业务流程，避免把已确认的补录误当成新训练。
            original = dict(draft, state="open", version=draft["version"]-1, activity_id=None, confirmed_revision=None)
            db.execute(insert, tuple(original.values()))
            db.execute("""UPDATE intake_draft SET state=%(state)s, version=%(version)s,
                          activity_id=%(activity_id)s, confirmed_revision=%(confirmed_revision)s
                          WHERE id=%(id)s""", draft)
    elif rows:
        db.executemany(insert, rows)
    # 校验所有字段而非仅比较条数，任何日期、文档指纹或原始 JSON 发生改变都要回滚。
    if Counter(db.execute(f"SELECT {fields} FROM {name}")) != Counter(rows):
        raise ValueError(f"{name} 迁移后内容不一致，已停止。")


def transfer(source: Path, target: Path) -> dict:
    """向空 MySQL 库一次性迁移并逐表核对。相同快照重跑不写入，不合并已有业务数据。"""
    snapshot = _snapshot(source)
    if set(snapshot) != V3_TABLES | {"knowledge_fts"}:
        raise ValueError("待迁移表与当前结构不一致。")
    fingerprint = sha256(json.dumps(snapshot, ensure_ascii=False).encode()).hexdigest()
    migrate(target)
    with connect(target) as db:
        db.begin_write()
        previous = db.execute("SELECT legacy_digest FROM racecoach_schema WHERE id=1").fetchone()[0]
        if previous == fingerprint:
            return {"changed": False}
        if previous or any(db.execute(f"SELECT 1 FROM {name} LIMIT 1").fetchone() for name in TABLES):
            raise ValueError("目标库已经有数据，拒绝覆盖。")
        for name, (columns, rows) in snapshot.items():
            _copy_rows(db, name, columns, rows)
        db.execute("UPDATE racecoach_schema SET legacy_digest=%s WHERE id=1", (fingerprint,))
    return {"changed": True, "counts": {name: len(data[1]) for name, data in snapshot.items()}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--db", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args()
    print(transfer(args.source, args.db))
