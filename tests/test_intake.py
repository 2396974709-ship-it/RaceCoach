"""验证手工训练、高驰详情补充及确认时的权限、并发和事务回滚。"""

import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from racecoach.api.app import create_app
from racecoach.storage.coros import save_connection
from racecoach.storage.coros_sync import SyncStorage
from racecoach.storage.database import connect

BASE = "http://127.0.0.1:8765"
MANUAL = "/api/v1/training/manual"
TRAININGS = "/api/v1/training/activities"
COROS = "/api/v1/training/coros"
DAY = "2025-04-03"


@pytest.fixture
def training_client(mysql_config):
    """每个测试用独立的真实 MySQL 和本机接口，无需远程模型或高驰令牌。"""
    path = mysql_config
    with TestClient(create_app(path), base_url=BASE) as client:
        yield client, path


def headers(key: str) -> dict:
    """生成与浏览器一致的请求来源和提交编号。"""
    return {"Origin": BASE, "Idempotency-Key": key}


def manual_form(version=None) -> dict:
    """一份混合手工课，含正式跑步总距离、短跑、力量、技术、体能及整课评分。"""
    return {"version": version, "basics": {"day": DAY, "kind": "run", "distance": 900}, "draft": {
        "rpe": "6", "minutes": "30", "seconds": "30",
        "entries": [
            {"kind": "sprint", "values": {"reps": "3", "distance": "300", "purpose": "专项速度", "intensity": "90%",
                                           "time": "42.65", "recovery": "120"}},
            {"kind": "strength", "values": {"exercise": "bench_press", "sets": "3", "amount": "8",
                                             "weightUnit": "kg", "weight": "42.5"}},
            {"kind": "technique", "values": {"exercise": "a_skip", "sets": "2", "amount": "30"}},
            {"kind": "conditioning", "values": {"exercise": "high_knees", "sets": "2", "amount": "24.25"}},
        ],
    }}


def source_activity(path, *, account="test-coros", external="lap-workout", segments=None, load=24,
                    starts_at="2025-04-03T09:00:00.000Z") -> str:
    """使用同步存储的真实写入方式建立或更新一条高驰活动。"""
    with connect(path) as db:
        db.begin_write()
        SyncStorage._save_activity(db, account, {
            "external_id": external, "timezone": "Asia/Shanghai", "local_date": DAY,
            "starts_at": starts_at, "distance_m": 900, "duration_ms": 367_000,
            "data": {"schema_version": 1, "kind": "run", "sport_name": "场地跑", "coros_training_load": load,
                     "segments": segments if segments is not None else source_laps()},
        })
        return db.execute("SELECT id FROM activity WHERE source='coros' AND account_ref=%s AND external_id=%s",
                          (account, external)).fetchone()[0]


def source_laps() -> list[dict]:
    """第一趟被手表切成两圈，中间两段恢复分别由用户和来源标明。"""
    return [{"segment_id": name, "distance_m": distance, "duration_ms": duration, "phase": phase}
            for name, distance, duration, phase in [
                ("a", 100, 15_000, None), ("b", 200, 26_000, None), ("r1", 0, 120_000, None),
                ("c", 300, 42_000, None), ("r2", 0, 120_000, "recovery"), ("d", 300, 44_000, None),
            ]]


def supplement_form(version=None, source_version=1) -> dict:
    """一次带来源分圈的补充，用一组描述三趟跑，选填用力评分。"""
    return {"source_version": source_version, "version": version, "draft": {
        "entries": [{"kind": "sprint", "values": {"mode": "laps", "first": "1", "last": "6",
                                                    "purpose": "专项速度", "intensity": "95%"}}],
        "rest": ["r1"], "rpe": "8",
    }}


def test_manual_create_reload_edit_and_delete(training_client):
    """不连接高驰也能保存并重读。新增、重试、编辑和删除均使用正式版本。"""
    client, path = training_client
    activity_id = str(uuid4())
    route = f"{MANUAL}/{activity_id}"
    original = manual_form()
    assert client.get(MANUAL).json()["trainings"] == []
    assert client.get(TRAININGS).json()["activities"] == []
    first = client.put(route, headers=headers("first"), json=original)
    assert first.status_code == 200, first.text
    assert first.json() == {"id": activity_id, "version": 1}
    assert client.put(route, headers=headers("first"), json=original).json() == first.json()
    rows = client.get(TRAININGS).json()["activities"]
    assert [(row["activity_id"], row["source"], row["local_date"], row["version"]) for row in rows] == [
        (activity_id, "manual", DAY, 1),
    ]
    assert client.get(route).json()["basics"] == original["basics"]
    with TestClient(create_app(path), base_url=BASE) as restarted:
        saved = restarted.get(MANUAL).json()["trainings"][0]
        assert saved["version"] == 1 and saved["basics"] == original["basics"]
        assert saved["draft"]["entries"] == original["draft"]["entries"]
    with connect(path) as db:
        distance, duration, raw = db.execute("SELECT distance_m,duration_ms,data_json FROM confirmed_activity_revision").fetchone()
        data = json.loads(raw)
        assert (distance, duration, data["srpe"]) == (900, 1_830_000, 183)
        assert data["distance_scope"] == "running_without_warmup_cooldown"
        assert data["sprint_groups"][0]["duration_ms_per_rep"] == 42650
        assert data["strength_sets"][0]["added_weight_g"] == 42500
        assert data["technique_blocks"][0]["distance_m_per_set"] == 30
        assert data["conditioning_blocks"][0]["active_duration_ms_per_set"] == 24250
    changed = deepcopy(original)
    changed["draft"]["rpe"] = "7"
    changed["basics"]["day"] = "2025-04-02"
    assert client.put(route, headers=headers("first"), json=changed).json()["code"] == "idempotency_conflict"
    changed["version"] = 1
    assert client.put(route, headers=headers("edit"), json=changed).json()["version"] == 2
    assert [(row["local_date"], row["version"]) for row in client.get(TRAININGS).json()["activities"]] == [
        ("2025-04-02", 2),
    ]
    assert client.get(route).json()["draft"]["rpe"] == "7"
    stale = client.delete(f"{route}?version=1", headers=headers("stale_delete"))
    assert stale.status_code == 409
    deleted = client.delete(f"{route}?version=2", headers=headers("delete"))
    assert deleted.status_code == 200 and deleted.json()["version"] == 3
    assert client.delete(f"{route}?version=2", headers=headers("delete")).json() == deleted.json()
    assert client.get(MANUAL).json()["trainings"] == []
    assert client.get(TRAININGS).json()["activities"] == []
    assert client.get(route).status_code == 404
    with connect(path) as db:
        assert db.execute("SELECT count(*) FROM activity_revision").fetchone()[0] == 3
        assert db.execute("SELECT @@foreign_key_checks").fetchone() == (1,)


def test_training_days_merge_sources_before_filtering_and_paging(training_client, monkeypatch):
    """混合记录共享日期和分页。只含手动记录的日期也能找到，换绑后仍显示手动记录。"""
    client, path = training_client
    # UTC 16:05 在档案时区已是 4 月 4 日，近一天应排除 4 月 3 日。
    monkeypatch.setattr("racecoach.storage.intake.now_utc",
                        lambda: datetime(2025, 4, 3, 16, 5, tzinfo=timezone.utc))
    save_connection(path, "test-coros", "dummy", {"fetched_at": "2025-04-03T12:00:00.000Z"})
    coros_id = source_activity(path)
    manual_ids = {}
    for day, kind in (("2025-04-04", "strength"), (DAY, "run"), ("2025-04-02", "technique")):
        activity_id = manual_ids[day] = str(uuid4())
        form = {"version": None, "basics": {"day": day, "kind": kind, "distance": None}, "draft": {}}
        response = client.put(f"{MANUAL}/{activity_id}", headers=headers(f"save-{day}"), json=form)
        assert response.status_code == 200, response.text

    first = client.get(TRAININGS, params={"limit": 1}).json()
    assert first["next_offset"] == 1
    assert [row["activity_id"] for row in first["activities"]] == [manual_ids["2025-04-04"]]
    second = client.get(TRAININGS, params={"limit": 1, "offset": first["next_offset"]}).json()
    assert second["next_offset"] == 2
    assert [(row["activity_id"], row["source"]) for row in second["activities"]] == [
        (coros_id, "coros"), (manual_ids[DAY], "manual"),
    ]
    assert second["activities"][0]["display_period"] == "afternoon"
    assert "display_period" not in second["activities"][1]
    last = client.get(TRAININGS, params={"limit": 1, "offset": second["next_offset"]}).json()
    assert last["next_offset"] is None
    assert [row["activity_id"] for row in last["activities"]] == [manual_ids["2025-04-02"]]

    runs = client.get(TRAININGS, params={"kind": "run", "limit": 1}).json()
    assert runs["activities"] == second["activities"] and runs["next_offset"] is None
    recent = client.get(TRAININGS, params={"days": 1}).json()
    assert recent["activities"] == first["activities"] and recent["timezone"] == "Asia/Shanghai"
    assert [row["activity_id"] for row in client.get("/api/v1/coros/activities").json()["activities"]] == [coros_id]

    save_connection(path, "another-account", "dummy", {"fetched_at": "2025-04-03T17:00:00.000Z"})
    switched = client.get(TRAININGS).json()
    assert {row["activity_id"] for row in switched["activities"]} == set(manual_ids.values())
    assert client.get(f"{MANUAL}/{manual_ids[DAY]}").status_code == 200


def test_dashboard_distinguishes_missing_values_and_sums_confirmed_training(training_client, monkeypatch):
    """手录和高驰训练一起算。设备零负荷、未知主观负荷和部分跑量互相独立。"""
    client, path = training_client
    monkeypatch.setattr("racecoach.storage.training_load.now_utc",
                        lambda: datetime(2025, 4, 6, 16, 5, tzinfo=timezone.utc))
    url = "/api/v1/dashboard"
    params = {"period_start": DAY, "period_end": DAY}
    assert client.get(url).json()["period_start"] == "2025-04-07"
    assert client.get(url, params={"period_start": DAY}).status_code == 422
    assert client.get(url, params={"period_start": DAY, "period_end": "2025-06-10"}).status_code == 422
    empty = client.get(url, params=params).json()
    assert empty["session_count"] == 0 and empty["srpe"]["value"] is None
    assert empty["estimated_running_m"]["total"] == 0 and empty["estimated_running_m"]["value"] is None

    manual = str(uuid4())
    assert client.put(f"{MANUAL}/{manual}", headers=headers("manual-load"), json=manual_form()).status_code == 200
    cycling = {"version": None, "basics": {"day": DAY, "kind": "cycling", "distance": 12_000}, "draft": {"minutes": "40"}}
    assert client.put(f"{MANUAL}/{uuid4()}", headers=headers("bike-load"), json=cycling).status_code == 200
    save_connection(path, "test-coros", "dummy", {"fetched_at": "2025-04-03T12:00:00.000Z"})
    source = source_activity(path, load=0)
    supplement = supplement_form()
    supplement["draft"]["entries"].append(
        {"kind": "strength", "values": {"exercise": "squat", "sets": "4", "amount": "8"}},
    )
    assert client.put(f"{COROS}/{source}", headers=headers("supp-load"), json=supplement).status_code == 200

    report = client.get(url, params=params).json()
    assert report["session_count"] == 3
    assert report["formal_running_m"] == {"value": 1800, "total": 2, "known": 2, "complete": 1}
    assert report["estimated_running_m"] == {"value": 1800, "total": 2, "known": 2,
                                           "formal_count": 1, "coros_count": 1}
    assert report["srpe"] == {"value": 183, "total": 3, "known": 1}
    assert report["coros_load"] == {"value": 0, "known": 1, "total": 1}
    assert next(group for group in report["sports"] if group["kind"] == "cycling")["distance_m"]["value"] == 12_000
    assert next(item for item in report["exercises"] if item["exercise"] == "bench_press")["amount"]["value"] == 24
    device = next(item for item in report["sessions"] if item["source"] == "coros")
    assert device["session_duration_ms"] is None and device["observed_duration_ms"] == 367_000
    assert device["sprint_groups"][0]["recovery_ms"]["value"] == 240_000

    assert source_activity(path, load=10) == source
    updated = client.get(url, params=params).json()
    assert updated["formal_running_m"] == {"value": 900, "total": 2, "known": 1, "complete": 1}
    assert updated["coros_load"]["value"] == 10
    assert next(item for item in updated["sessions"] if item["source"] == "coros")["needs_review"] is True
    squat = next(item for item in updated["exercises"] if item["exercise"] == "squat")
    assert (squat["sets"]["value"], squat["per_set"], squat["amount"]["value"]) == (4, 8, 32)

    # 修改了旧记录已有的开始时间，就要重核范围，之前的动作不会直接合计到新时段。
    assert source_activity(path, load=10, starts_at="2025-04-03T11:00:00.000Z") == source
    moved = client.get(url, params=params).json()
    assert all(item["exercise"] != "squat" for item in moved["exercises"])


def test_coro_supplement_persists_on_one_activity_and_rechecks_source(training_client):
    """同一活动保留原始数据。来源无关字段变化可沿用分组，实际分圈变化会提示重新确认。"""
    client, path = training_client
    save_connection(path, "test-coros", "dummy", {"fetched_at": "2025-04-03T12:00:00.000Z"})
    activity_id = source_activity(path)
    route = f"{COROS}/{activity_id}"
    assert client.get(route).json()["segments"] == source_laps()
    first = client.put(route, headers=headers("s1"), json=supplement_form())
    assert first.status_code == 200 and first.json()["version"] == 2
    assert client.put(route, headers=headers("s1"), json=supplement_form()).json() == first.json()
    page = client.get("/api/v1/coros/activities").json()["activities"]
    assert len(page) == 1 and page[0]["has_supplement"] and page[0]["distance_m"] == 900
    with connect(path) as db:
        row = db.execute("SELECT base_version,distance_m,duration_ms,data_json FROM confirmed_activity_revision "
                         "WHERE kind='supplement'").fetchone()
        data = json.loads(row[3])
        assert row[:3] == (1, None, None)
        assert data["srpe"] is None and data["rpe"] == 8
        assert [block["distance_m"] for block in data["work_blocks"]] == [300, 300, 300]
        assert [block["recovery_ms"] for block in data["work_blocks"]] == [120000, 120000, None]
    assert source_activity(path, load=25) == activity_id
    carried = client.get(route).json()
    assert carried["source_version"] == 3 and carried["version"] == 2 and not carried["needs_review"]
    assert carried["draft"]["entries"] == supplement_form()["draft"]["entries"]
    assert client.put(route, headers=headers("stale-source"), json=supplement_form(2)).json()["code"] == "source_version_conflict"
    changed_laps = source_laps()
    changed_laps[1]["duration_ms"] += 1000
    source_activity(path, segments=changed_laps)
    latest = client.get(route).json()
    assert latest["needs_review"] and latest["draft"]["entries"] == []
    assert latest["draft"]["rpe"] == "8" and latest["draft"]["rest"] == ["r1"]
    save_connection(path, "second-coros", "different", {"fetched_at": "2025-04-03T12:01:00.000Z"})
    assert client.get(route).status_code == 404
    assert client.put(route, headers=headers("s1"), json=supplement_form()).status_code == 404


@pytest.mark.parametrize("problem", ["metric", "date", "future", "weight", "missing_rest", "seconds", "sport_distance"])
def test_bad_manual_inputs_leave_no_partial_data(training_client, problem):
    """不合法的小数、日期、动作、分圈、时间和距离都不会产生正式记录。"""
    client, path = training_client
    form = manual_form()
    if problem == "metric":
        form["draft"]["entries"][0]["values"]["distance"] = "-300"
    elif problem == "date":
        form["basics"]["day"] = "2025-02-30"
    elif problem == "future":
        form["basics"]["day"] = "9999-01-01"
    elif problem == "weight":
        form["draft"]["entries"][1]["values"]["exercise"] = "crunch"
    elif problem == "missing_rest":
        form["draft"]["rest"] = ["wrong-activity-lap"]
    elif problem == "seconds":
        form["draft"]["seconds"] = "60"
    else:
        form["basics"]["kind"] = "strength"
    response = client.put(f"{MANUAL}/{uuid4()}", headers=headers("invalid"), json=form)
    assert response.status_code == 422, response.text
    with connect(path) as db:
        for table in ("profile", "activity", "activity_revision", "intake_draft", "operation"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_invalid_supplement_cannot_duplicate_or_overwrite_source(training_client):
    """拒绝跨组重复使用同一跑动圈，并拒绝通过额外字段传入高驰来源距离。"""
    client, path = training_client
    save_connection(path, "test-coros", "dummy", {"fetched_at": "2025-04-03T12:00:00.000Z"})
    route = f"{COROS}/{source_activity(path)}"
    form = supplement_form()
    form["draft"]["entries"] *= 2
    assert "只能归入一个" in client.put(route, headers=headers("overlap"), json=form).json()["detail"]
    assert client.put(route, headers=headers("overwrite"), json={**supplement_form(), "distance_m": 5}).status_code == 422
    assert client.get(route).json()["version"] is None


def test_two_writers_and_two_retries(training_client):
    """并发重试只确认一次，并发编辑同一版本时只能有一个成功。"""
    client, path = training_client
    route = f"{MANUAL}/{uuid4()}"

    def parallel(forms):
        """两个线程从同一起点提交，检验数据库锁内的查重和版本比较。"""
        start = Barrier(2)

        def submit(item):
            """等待同伴后通过真实 HTTP 路由写入同一份数据库。"""
            start.wait(timeout=5)
            key, form = item
            return client.put(route, headers=headers(key), json=form)

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(submit, forms))

    original = manual_form()
    duplicates = parallel([("create", original), ("create", original)])
    assert [row.status_code for row in duplicates] == [200, 200]
    assert duplicates[0].json() == duplicates[1].json()
    a, b = manual_form(1), manual_form(1)
    a["draft"]["rpe"], b["draft"]["rpe"] = "4", "9"
    writes = parallel([("edit-a", a), ("edit-b", b)])
    assert sorted(response.status_code for response in writes) == [200, 409]
    with connect(path) as db:
        assert db.execute("SELECT count(*) FROM activity_revision").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM operation").fetchone()[0] == 2


def test_failed_receipt_rolls_back_and_same_request_can_retry(training_client):
    """故意让事务最后一步失败，验证活动、草稿和初始档案都回滚后可原样重试。"""
    client, path = training_client
    route = f"{MANUAL}/{uuid4()}"
    form = manual_form()
    with connect(path) as db:
        db.execute("""CREATE TRIGGER test_stop_receipt BEFORE INSERT ON operation FOR EACH ROW SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='test forced error'""")
    result = client.put(route, headers=headers("retry-after-failure"), json=form)
    assert result.status_code == 503 and result.json()["code"] == "training_storage_unavailable"
    with connect(path) as db:
        for table in ("profile", "activity", "activity_revision", "intake_draft", "operation"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        db.execute("DROP TRIGGER test_stop_receipt")
    assert client.put(route, headers=headers("retry-after-failure"), json=form).json()["version"] == 1


def test_write_rejects_cross_origin_and_limited_payload(training_client):
    """先检查写入来源，其次限制提交格式、编号及正文大小。"""
    client, _ = training_client
    route = f"{MANUAL}/{uuid4()}"
    assert client.put(route, headers={"Origin": "https://unrelated.example"}, json=manual_form()).status_code == 403
    assert client.put(route, headers={"Origin": BASE}, json=manual_form()).status_code == 422
    assert client.put(route, headers=headers("type"), content="invalid").status_code == 415
    assert client.put(route, headers={**headers("large"), "Content-Type": "application/json"},
                      content=b"x" * 262_145).status_code == 413
