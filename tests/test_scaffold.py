"""验证 MySQL 建库、并发安全、健康检查与静态页面。"""

import re

import pytest
from fastapi.testclient import TestClient

from racecoach.api.app import create_app
from racecoach.storage.database import (
    BUSINESS_TABLES, SCHEMA_VERSION, DatabaseLayoutError, connect, migrate, prepare_database,
)


def test_migration_can_run_twice(mysql_config):
    """空库可以重复初始化。检查业务表、外键、触发器和中文索引。"""
    migrate(mysql_config)
    migrate(mysql_config)
    with connect(mysql_config) as db:
        tables = {name for (name,) in db.execute("SELECT table_name FROM information_schema.tables "
                                                "WHERE table_schema=DATABASE() AND engine='InnoDB'")}
        assert tables == BUSINESS_TABLES | {"racecoach_schema", "knowledge_fts", "knowledge_vector"}
        assert db.execute("SELECT @@foreign_key_checks").fetchone() == (1,)
        assert len(db.execute("SHOW TRIGGERS").fetchall()) == 27
        assert db.execute("SHOW INDEX FROM knowledge_fts WHERE Index_type='FULLTEXT'").fetchone()


def test_legacy_database_is_preserved(mysql_config):
    """拒绝在其他应用的库里建表，原始数据不受影响。"""
    with connect(mysql_config) as db:
        db.execute("CREATE TABLE old_data (detail TEXT)")
        db.execute("INSERT INTO old_data VALUES ('keep')")
    with pytest.raises(DatabaseLayoutError):
        migrate(mysql_config)
    with connect(mysql_config) as db:
        assert db.execute("SELECT detail FROM old_data").fetchone() == ("keep",)


def test_database_identifier_is_checked(mysql_config):
    """建库指纹不匹配时拒绝使用。"""
    prepare_database(mysql_config)
    with connect(mysql_config) as db:
        db.execute("UPDATE racecoach_schema SET fingerprint='bad'")
    with pytest.raises(DatabaseLayoutError):
        prepare_database(mysql_config)


def test_local_home_health_and_assets(mysql_config):
    """验证首页引用的是同一版本的脚本与样式，并检查健康接口和地址限制。"""
    path = mysql_config
    with TestClient(create_app(path), base_url="http://127.0.0.1:8765") as client:
        home = client.get("/")
        assert home.status_code == 200
        assert 'lang="zh-CN"' in home.text
        assert 'id="sync-coros"' in home.text
        assert 'id="activity-list" hidden' in home.text
        assert 'id="activity-kind"' in home.text and 'id="activity-period"' in home.text
        assert 'id="coach-nav" href="#coach"' in home.text
        assert 'id="coach-input"' in home.text and 'id="coach-messages"' in home.text
        assert 'aria-controls="fitness-dialog"' in home.text
        assert '<dialog class="fitness-dialog" id="fitness-dialog"' in home.text
        assert '<dialog class="intake-dialog laps-dialog" id="activity-laps-dialog"' in home.text
        assert home.headers["X-Request-ID"]
        assert 'href="#goals"' in home.text and 'id="goals-page"' in home.text
        assert 'href="#profile"' in home.text and 'id="profile-page"' in home.text
        script = re.search(r'src="(/assets/ui-[0-9a-f]{12}/main\.js)"', home.text)
        assert script is not None
        asset_dir = script.group(1).rsplit("/", 1)[0]
        assert f'href="{asset_dir}/styles.css"' in home.text
        # 子模块会从入口所在目录加载，必须和本次编译结果一致。
        for name in ("main.js", "api.js", "intake.js", "intake_data.js", "intake_catalog.js", "manual_intake.js",
                     "combined.js", "activity_period.js", "activity_laps.js", "training_load.js", "coach_chat.js", "profile.js", "profile_fields.js",
                     "goal_form.js", "race_goals.js", "race_time.js", "styles.css"):
            versioned = client.get(f"{asset_dir}/{name}")
            latest = client.get("/styles.css" if name == "styles.css" else f"/assets/{name}")
            assert versioned.status_code == latest.status_code == 200
            assert versioned.content == latest.content

        health = client.get("/api/v1/health")
        assert health.json() == {"status": "ok", "schema_version": SCHEMA_VERSION}
        assert health.headers["X-Request-ID"] != home.headers["X-Request-ID"]

        invalid_host = client.get("/api/v1/health", headers={"Host": "example.com"})
        assert invalid_host.status_code == 400


def test_health_reports_missing_database_without_recreating_it(mysql_config):
    """验证运行中移走档案表时，健康检查报错并保留恢复机会。"""
    path = mysql_config
    app = create_app(path)
    with connect(path) as db:
        db.execute("RENAME TABLE profile TO hidden_profile")
    with TestClient(app, base_url="http://localhost:8765") as client:
        response = client.get("/api/v1/health")
        assert response.status_code == 503
        assert response.headers["Content-Type"].startswith("application/problem+json")
        assert response.json()["request_id"] == response.headers["X-Request-ID"]
        assert response.json()["code"] == "database_unavailable"
        with connect(path) as db:
            assert not db.execute("SHOW TABLES LIKE 'profile'").fetchone()
