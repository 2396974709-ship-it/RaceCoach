"""验证 v4 档案拆分、断点续跑和按成绩的并发控制。"""

import json
from hashlib import sha256
from uuid import uuid4

import pymysql
import pytest
from fastapi.testclient import TestClient

from racecoach.api.app import create_app
from racecoach.storage.database import MIGRATION, Connection, connect, migrate, statements
from racecoach.storage.profile import read_profile

BASE = "http://127.0.0.1:8765"


def race(ms):
    """构造未带新类别字段的旧跑步成绩，以验证默认实测语义。"""
    return dict(type="race_time", measured_on="2025-01-01", id=str(uuid4()), distance_m=800,
                time_ms=ms, source="test", start="standing", timing="manual")


def old_database(path):
    """按真实 v4 脚本创建旧档案，同时保留安全状态、半马、力量、空值及高驰原文。"""
    scripts = [p.read_text(encoding="utf8") for p in (MIGRATION, MIGRATION.with_name("004_conversation.sql"))]
    old = dict(personal={"birth_year": 1998, "weight_g": 63200},
               training={"status": "returning", "returned_on": "2024-01-01", "experience_months": 0},
               preferences={"allow_double": False, "days_off": [2], "venues": ["hill", "track"],
                            "availability": [{"weekday": 1, "from": "08:00", "to": "09:00"}]},
               references=[race(120000), race(122000), dict(race(5111222), distance_m=21097.5, category="pb"),
                           dict(type="strength_1rm", id=str(uuid4()), measured_on="2025-01-01",
                                exercise_key="squat", weight_g=115500)],
               coros_profile={"data": {"text": ["中文快照"]}})
    with connect(path) as db:
        for script in scripts:
            for sql in statements(script):
                db.execute(sql)
        db.execute("INSERT INTO racecoach_schema(id,version,fingerprint) VALUES(1,4,%s)",
                   (sha256("".join(scripts).encode()).hexdigest(),))
        db.execute("INSERT INTO profile VALUES(1,7,'Asia/Shanghai','paused',2,%s)", (json.dumps(old),))
    return old


def test_interrupted_upgrade(mysql_config, monkeypatch):
    """模拟回填途中、回填提交后和移除旧列后中断。每个节点可重启，不重写已核验数据。"""
    old = old_database(mysql_config)
    execute = Connection.execute

    def interrupt(self, sql, args=None):
        """在指定数据库操作前模拟连接断开。"""
        if sql.startswith(fault):
            raise pymysql.OperationalError("interrupted")
        return execute(self, sql, args)

    with monkeypatch.context() as patch:
        patch.setattr(Connection, "execute", interrupt)
        for fault in ("INSERT INTO athlete_reference", "ALTER TABLE profile DROP COLUMN",
                      "UPDATE racecoach_schema SET version="):
            with pytest.raises(pymysql.OperationalError, match="interrupted"):
                migrate(mysql_config)
            with connect(mysql_config) as db:
                if fault.startswith("INSERT"):
                    assert db.execute("SELECT COUNT(*) FROM athlete_reference").fetchone()[0] == 0
                    assert json.loads(db.execute("SELECT data_json FROM profile").fetchone()[0]) == old
                else:
                    assert db.execute("SELECT COUNT(*) FROM athlete_reference").fetchone()[0] == 4
    migrate(mysql_config)
    migrate(mysql_config)
    page = read_profile(mysql_config)
    assert page["version"] == 7 and page["results"][0]["latest_id"] == old["references"][1]["id"]
    assert page["data"]["references"][2]["distance_m"] == 21097.5
    assert page["data"]["preferences"]["allow_double"] is False
    with connect(mysql_config) as db:
        assert not db.execute("SHOW COLUMNS FROM profile LIKE 'data_json'").fetchone()
        assert db.execute("SELECT safety_state,safety_epoch FROM profile").fetchone() == ("paused", 2)
        assert json.loads(db.execute("SELECT coros_profile_json FROM profile").fetchone()[0]) == old["coros_profile"]
        with pytest.raises(pymysql.MySQLError):
            db.execute("UPDATE athlete_reference SET weight_g=1 WHERE type='race_time'")


def test_edit_individual_results(mysql_config):
    """不同记录和身体信息能独立更新。同一成绩旧版本、旧版整表覆盖和越界出生年份均被拒绝。"""
    old_database(mysql_config)
    with TestClient(create_app(mysql_config), base_url=BASE) as http:
        page = http.get("/api/v1/profile").json()
        a, b = page["data"]["references"][:2]

        def update(key=None, **body):
            """各窗口均持有最初读取的档案版本。"""
            return http.put("/api/v1/profile", json=dict(base_revision_id=7, **body),
                            headers={"Origin": BASE, "Idempotency-Key": key or str(uuid4())})

        change = dict(id=a["id"], version=1, record=dict(a, time_ms=116000))
        assert update("first", reference_change=change).is_success
        assert update("first", reference_change=change).is_success
        assert update(reference_change=change).status_code == 409
        assert update(references=[]).status_code == 409
        assert update(reference_change=dict(id=b["id"], version=1, record=None)).is_success
        assert update(details_token=page["details_token"], personal={"birth_year": 1999}).is_success
        assert update(details_token=page["details_token"], personal={"birth_year": 1993}).status_code == 409
        after = http.get("/api/v1/profile").json()
        assert after["reference_versions"][a["id"]] == 2 and b["id"] not in after["reference_versions"]
        assert after["data"]["personal"]["birth_year"] == 1999
        assert after["data"]["references"][0]["time_ms"] == 116000
        assert len(after["data"]["references"]) == 3
        assert http.put("/api/v1/profile", headers={"Origin": BASE, "Idempotency-Key": "invalid"},
                        json={"base_revision_id": after["version"], "personal": {"birth_year": 2026}}).status_code == 422


def test_first_record_and_details(mysql_config):
    """空库同时打开两个窗口，一边先登记成绩，另一边仍能保存基本资料。"""
    with TestClient(create_app(mysql_config), base_url=BASE) as http:
        initial = http.get("/api/v1/profile").json()
        record = race(120000)

        def submit(**changes):
            """同一档案初始版本下，每次独立编辑使用新的提交编号。"""
            return http.put("/api/v1/profile", json=dict(base_revision_id=0, **changes),
                            headers={"Origin": BASE, "Idempotency-Key": str(uuid4())})

        change = dict(id=record["id"], version=0, record=record)
        assert submit(reference_change=change).is_success
        assert submit(reference_change=change).status_code == 409
        duplicate = dict(record, id=str(uuid4()))
        assert submit(reference_change=dict(change, id=duplicate["id"], record=duplicate)).status_code == 422
        assert submit(details_token=initial["details_token"], personal={"height_cm": 179}).is_success
        saved = http.get("/api/v1/profile").json()
        assert saved["data"]["personal"]["height_cm"] == 179
        assert saved["reference_versions"] == {record["id"]: 1}


def test_interrupted_then_old_source_changed(mysql_config, monkeypatch):
    """回填提交后原 JSON 被旧进程改过时，拒绝丢弃新内容。"""
    old_database(mysql_config)
    original = Connection.execute

    def interrupt(self, sql, args=None):
        """仅中断最后一步清理旧列，保留前面已提交的拆分结果。"""
        if sql.startswith("ALTER TABLE profile DROP COLUMN"):
            raise pymysql.OperationalError("interrupted")
        return original(self, sql, args)

    with monkeypatch.context() as patch:
        patch.setattr(Connection, "execute", interrupt)
        with pytest.raises(pymysql.OperationalError):
            migrate(mysql_config)
    with connect(mysql_config) as db:
        db.execute("UPDATE profile SET data_json=JSON_SET(data_json,'$.personal.height_cm',175)")
    with pytest.raises(ValueError, match="不一致"):
        migrate(mysql_config)
    with connect(mysql_config) as db:
        assert json.loads(db.execute("SELECT data_json FROM profile").fetchone()[0])["personal"]["height_cm"] == 175


def test_legacy_swap_and_single_record_rollback(mysql_config, monkeypatch):
    """兼容旧页面交换两条成绩。新版写入后若登记回执失败，成绩和版本一同回滚。"""
    from racecoach.storage import profile

    old_database(mysql_config)
    with TestClient(create_app(mysql_config), base_url=BASE) as http:
        page = http.get("/api/v1/profile").json()
        records = page["data"]["references"]
        a, b = records[:2]
        a["time_ms"], b["time_ms"] = b["time_ms"], a["time_ms"]
        response = http.put("/api/v1/profile", json=dict(base_revision_id=7, references=records),
                            headers={"Origin": BASE, "Idempotency-Key": "swap"})
        assert response.is_success
        before = http.get("/api/v1/profile").json()
        assert before["data"]["references"] == records
        assert [before["reference_versions"][r["id"]] for r in records] == [2, 2, 1, 1]

        def fail(*args):
            """模拟更新已执行但操作回执尚未写入时中断。"""
            raise pymysql.OperationalError("interrupted")

        monkeypatch.setattr(profile, "_record_operation", fail)
        change = dict(id=a["id"], version=2, record=dict(a, time_ms=118000))
        response = http.put("/api/v1/profile", json=dict(base_revision_id=8, reference_change=change),
                            headers={"Origin": BASE, "Idempotency-Key": "rollback"})
        assert response.status_code == 503
        assert http.get("/api/v1/profile").json() == before
