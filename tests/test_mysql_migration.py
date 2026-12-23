"""用无个人数据的旧库和真实 MySQL 检验迁移、重复执行与跨表回滚。"""

import sqlite3

import pymysql
import pytest

from racecoach.import_sqlite import TABLES, transfer
from racecoach.storage.database import connect, migrate


def _legacy_file(path, target):
    """生成最小 v2 快照，包含手动训练、版本和已确认草稿。"""
    migrate(target)
    source = sqlite3.connect(path)
    try:
        with connect(target) as db, source:
            source.execute("PRAGMA application_id=1380143692")
            source.execute("PRAGMA user_version=2")
            for name in TABLES:
                columns = [field[0] for field in db.execute(f"SELECT * FROM {name} LIMIT 0").description]
                if name == "profile":
                    columns = ["id","version","timezone","safety_state","safety_epoch","data_json"]
                source.execute(f"CREATE TABLE {name} ({','.join(columns)})")
            source.execute("INSERT INTO profile VALUES (1,1,'Asia/Shanghai','clear',0,'{}')")
            source.execute("INSERT INTO activity VALUES ('A',1,'manual','',NULL,NULL)")
            source.execute("""INSERT INTO activity_revision VALUES
                           ('A',1,'manual',NULL,'Asia/Shanghai','2026-12-10',NULL,NULL,NULL,'hash','{}',NULL)""")
            source.execute("INSERT INTO intake_draft VALUES ('D',1,2,'confirmed','A',1,'2026-12-11','{}')")
    finally:
        source.close()


def test_import_replays_confirmation_once(tmp_path, mysql_config):
    """保留来源编号及确认结果。同一快照只导入一次，后续新增数据不能被覆盖。"""
    path = tmp_path / "v2.sqlite3"
    _legacy_file(path, mysql_config)
    assert transfer(path, mysql_config)["changed"]
    with connect(mysql_config) as db:
        assert db.execute("SELECT activity_id,version FROM confirmed_activity_revision").fetchone() == ("A", 1)
        db.execute("UPDATE profile SET version=2")
    assert not transfer(path, mysql_config)["changed"]
    with connect(mysql_config) as db:
        assert db.execute("SELECT version FROM profile").fetchone() == (2,)


def test_import_failure_rolls_back_all_tables(tmp_path, mysql_config):
    """最后的确认失败时，档案、活动和迁移标记一起回滚。"""
    path = tmp_path / "v2.sqlite3"
    _legacy_file(path, mysql_config)
    with connect(mysql_config) as db:
        db.execute("""CREATE TRIGGER fail_confirmation BEFORE UPDATE ON intake_draft
                    FOR EACH ROW SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='forced failure'""")
    with pytest.raises(pymysql.Error, match="forced failure"):
        transfer(path, mysql_config)
    with connect(mysql_config) as db:
        assert db.execute("SELECT COUNT(*) FROM profile").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM activity").fetchone() == (0,)
        assert db.execute("SELECT legacy_digest FROM racecoach_schema").fetchone() == (None,)
        db.execute("DROP TRIGGER fail_confirmation")
    assert transfer(path, mysql_config)["changed"]


def test_import_refuses_existing_business_data(tmp_path, mysql_config):
    """只允许导入空库，即使现有库只有一份档案也不能覆盖。"""
    path = tmp_path / "v2.sqlite3"
    _legacy_file(path, mysql_config)
    with connect(mysql_config) as db:
        db.execute("INSERT INTO profile(id,version,timezone,safety_state,safety_epoch) VALUES(1,3,'Asia/Shanghai','clear',0)")
    with pytest.raises(ValueError, match="拒绝覆盖"):
        transfer(path, mysql_config)
    with connect(mysql_config) as db:
        assert db.execute("SELECT version FROM profile").fetchone() == (3,)
