"""验证组合训练的真实接口、正式距离、来源版本和写事务。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from racecoach.api.app import create_app
from racecoach.storage.coros import save_connection
from racecoach.storage.coros_sync import SyncStorage
from racecoach.storage.database import SCHEMA_VERSION, connect, migrate, schema_version

BASE = "http://127.0.0.1:8765"
ROUTE = "/api/v1/training/combined"
DAY = "2026-11-21"
START = datetime(2026, 11, 21, 10, tzinfo=timezone.utc)


def headers(key):
    """返回合法写入的页面来源和独立提交编号。"""
    return {"Origin": BASE, "Idempotency-Key": key}


def instant(seconds):
    """生成与同步一致的绝对时间格式。"""
    return (START + timedelta(seconds=seconds)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def source(db_path, external, distance, start, duration, *, laps=None, account="member", metric=None, day=DAY, kind="run"):
    """从同步存储创建或更新一条活动，使用真实版本和外键。"""
    with connect(db_path) as db:
        db.begin_write()
        SyncStorage._save_activity(db, account, {
            "external_id": external, "timezone": "Asia/Shanghai", "local_date": day,
            "starts_at": instant(start) if start is not None else None,
            "ends_at": instant(start + duration) if start is not None else None,
            "distance_m": distance, "duration_ms": duration * 1000,
            "data": {"kind": kind, "sport_name": "场地跑" if kind == "run" else "力量", "average_heart_rate_bpm": metric,
                     **({"coros_lap_groups": laps} if laps is not None else {})},
        })
        return db.execute("SELECT id FROM activity WHERE account_ref=%s AND external_id=%s",
                          (account, external)).fetchone()[0]


@pytest.fixture
def setup_training(mysql_config):
    """准备测试账号与独立数据库，测试通过真实 HTTP 路由执行。"""
    path = mysql_config
    app = create_app(path)
    save_connection(path, "member", "unneeded", {"fetched_at": instant(0)})
    with TestClient(app, base_url=BASE) as client:
        yield client, path


def whole(ids, distances):
    """构造每条来源只对应一趟的表单，实际距离由用户逐趟确认。"""
    return {"version": None, "rpe": 6, "gaps_ms": [None] * (len(ids) - 1), "sources": [
        {"activity_id": key, "source_version": 1, "mode": "whole",
         "parts": [{"phase": "work", "distance_m": distance, "purpose": "专项速度", "intensity": f"{85 + i}%"}]}
        for i, (key, distance) in enumerate(zip(ids, distances))]}


def test_six_records_preview_save_reload_edit_and_dissolve(setup_training):
    """六条活动组成一堂，恢复不等长，原始距离保留且正式跑量只算一次。"""
    client, path = setup_training
    distances = [398, 297, 197] * 2
    starts = [0, 180, 285, 555, 735, 840]
    times = [60, 45, 30, 60, 45, 30]
    ids = [source(path, f"one-{i}", d, start, duration) for i, (d, start, duration) in enumerate(zip(distances, starts, times))]
    form = whole(ids, [400, 300, 200] * 2)
    form["gaps_ms"] = [120000, 60000, 240000, 120000, 60000]
    url = f"{ROUTE}/{uuid4()}"
    preview = client.post(f"{url}/preview", json=form, headers=headers("preview"))
    assert preview.status_code == 200, preview.text
    data = preview.json()
    assert data["running_distance_m"] == 1800
    assert data["session_duration_ms"] == 870000 and data["srpe"] == 87
    assert [row["device_distance_m"] for row in data["segments"] if row["phase"] == "work"] == distances
    assert [row["distance_m"] for row in data["work_blocks"]] == [400, 300, 200] * 2
    assert all(row["pace_ms_per_km"] == 150000 for row in data["segments"] if row["phase"] == "work")
    assert len(client.get("/api/v1/coros/activities").json()["activities"]) == 6
    saved = client.put(url, json=form, headers=headers("save"))
    assert saved.status_code == 200, saved.text
    assert client.put(url, json=form, headers=headers("save")).json() == saved.json()
    assert client.put(url, json={**form, "rpe": 8}, headers=headers("save")).status_code == 409
    listing = client.get("/api/v1/coros/activities?limit=1").json()
    assert len(listing["activities"]) == 1 and listing["next_offset"] is None
    assert listing["activities"][0]["member_count"] == 6 and listing["activities"][0]["distance_m"] == 1800
    report = client.get("/api/v1/dashboard", params={"period_start": DAY, "period_end": DAY}).json()
    assert report["session_count"] == 1
    # 六条来源分属不同强度，但同一目的只计一堂，手表原始距离不再相加。
    speed, = report["purposes"]
    assert speed["session_count"] == 1 and speed["reps"] == 6 and speed["distance_m"]["value"] == 1800
    assert speed["recovery_ms"]["value"] == sum(form["gaps_ms"])
    assert report["formal_running_m"] == {"value": 1800, "known": 1, "total": 1, "complete": 1}
    assert report["srpe"] == {"value": 87, "known": 1, "total": 1}
    assert report["coros_load"] == {"value": None, "known": 0, "total": 6}
    assert [row["activity_id"] for row in report["sessions"][0]["device_activities"]] == ids
    detail = client.get(url).json()
    assert detail["data"]["source_snapshots"][0]["ends_at"] == instant(60)
    assert detail["data"]["segments"] == data["segments"]
    assert client.put(f"/api/v1/training/coros/{ids[0]}", json={"source_version": 1, "version": None,
                      "draft": {"rpe":"8"}}, headers=headers("single")).status_code == 409
    edited = client.put(url, json={**form, "version": 1, "rpe": 7}, headers=headers("edit"))
    assert edited.json()["version"] == 2
    assert client.delete(f"{url}?version=1", headers=headers("stale")).status_code == 409
    decoded = client.delete(f"{url}?version=2", headers=headers("dissolve"))
    assert decoded.status_code == 200
    assert client.delete(f"{url}?version=2", headers=headers("dissolve")).json() == decoded.json()
    assert len(client.get("/api/v1/coros/activities").json()["activities"]) == 6
    assert client.get(url).status_code == 404
    with connect(path) as db:
        assert db.execute("SELECT count(*) FROM training_activity").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM activity_revision WHERE kind='source'").fetchone()[0] == 6


def laps(prefix):
    """400 米被切成两圈，300 米、200 米各占一圈，中间两段恢复不同。"""
    return [{"segment_id": f"{prefix}{index}", "distance_m": dist, "duration_ms": seconds * 1000, "phase": phase}
            for index, (dist, seconds, phase) in enumerate([
                (200, 30, None), (198, 30, None), (5, 120, "recovery"),
                (297, 45, None), (0, 60, "recovery"), (197, 30, None),
            ])]


def test_two_lapped_groups_count_each_recovery_only_once(setup_training):
    """两条大组通过圈边界拼成六趟，原地恢复的 GPS 距离不计入跑量。"""
    client, path = setup_training
    first = laps("a")
    duplicate = [{**lap, "segment_id": "copy-" + lap["segment_id"]} for lap in first]
    ids = [source(path, "group1", 897, 0, 315, laps=[first, duplicate]),
           source(path, "group2", 897, 555, 315, laps=[laps("b")])]
    sources = client.get(ROUTE + "/sources", params={"ids": ",".join(ids)}).json()
    assert len(sources[0]["lap_groups"]) == 1
    assert len(client.get(f"/api/v1/training/coros/{ids[0]}").json()["segments"]) == 6
    members = []
    for prefix, key in zip(("a", "b"), ids):
        members.append({"activity_id": key, "source_version": 1, "mode": "laps", "lap_group": prefix + "0", "parts": [
            {"phase": "work", "lap_ids": [prefix + "0", prefix + "1"], "distance_m": 400},
            {"phase": "recovery", "lap_ids": [prefix + "2"], "recovery_kind": "stationary"},
            {"phase": "work", "lap_ids": [prefix + "3"], "distance_m": 300},
            {"phase": "recovery", "lap_ids": [prefix + "4"], "recovery_kind": "walk"},
            {"phase": "work", "lap_ids": [prefix + "5"], "distance_m": 200},
        ]})
    form = {"version": None, "sources": members, "gaps_ms": [240000]}
    url = f"{ROUTE}/{uuid4()}"
    response = client.put(url, headers=headers("two-groups"), json=form)
    assert response.status_code == 200, response.text
    data = client.get(url).json()["data"]
    assert data["running_distance_m"] == 1800 and data["session_duration_ms"] == 870000
    assert [row["duration_ms"] for row in data["segments"] if row["phase"] == "recovery"] == [120000,60000,240000,120000,60000]
    assert data["segments"][0]["device_distance_m"] == 398 and data["segments"][0]["duration_ms"] == 60000
    members[0]["parts"][2]["lap_ids"] = ["a1"]
    assert client.put(url, headers=headers("duplicate-circle"), json={**form, "version": 1}).status_code == 422


def test_short_gap_keeps_noon_boundary_in_the_same_period(setup_training):
    """不足 30 分钟的相邻记录沿用同一显示时段，隔天仍由服务端拦截。"""
    client, path = setup_training
    before_noon = source(path, "morning", 150, -21_660, 23)  # 中国当地 11:59:00。
    after_noon = source(path, "afternoon", 150, -21_480, 22)  # 中国当地 12:02:00。
    tomorrow = source(path, "another-day", 150, None, 23, day="2026-11-22")
    other_ids = [before_noon, tomorrow]
    url = f"{ROUTE}/{uuid4()}"
    candidates = client.get(f"{ROUTE}/sources", params={"ids": ",".join(other_ids)})
    preview = client.post(f"{url}/preview", json=whole(other_ids, [150, 150]), headers=headers("wrong-preview"))
    save = client.put(url, json=whole(other_ids, [150, 150]), headers=headers("wrong-save"))
    for result in (candidates, preview, save):
        assert result.status_code == 422 and result.json()["code"] == "training_date_mismatch"
    with connect(path) as db:
        assert not db.execute("SELECT 1 FROM training_activity").fetchone()
    save = client.put(url, json=whole([before_noon, after_noon], [150, 150]), headers=headers("cross-noon"))
    assert save.status_code == 200
    assert len(client.get(url).json()["sources"]) == 2


def test_reject_new_combination_across_display_periods(setup_training):
    """同一天分在不同时段的记录不能通过候选、预览或直接保存跨时段归课。"""
    client, path = setup_training
    early = source(path, "early", 150, -34200, 1200)  # 08:30–08:50。
    morning = source(path, "morning", 150, -30300, 600)  # 09:35 开始，相隔 45 分钟。
    listing = client.get("/api/v1/coros/activities", params={"by_day": True}).json()["activities"]
    periods = {row["activity_id"]: row["display_period"] for row in listing}
    assert periods == {early: "early", morning: "morning"}
    form = whole([early, morning], [150, 150])
    url = f"{ROUTE}/{uuid4()}"
    results = [client.get(f"{ROUTE}/sources", params={"ids": f"{early},{morning}"}),
               client.post(f"{url}/preview", json=form, headers=headers("preview")),
               client.put(url, json=form, headers=headers("save"))]
    assert all(result.status_code == 409 and result.json()["code"] == "training_period_mismatch" for result in results)
    with connect(path) as db:
        assert db.execute("SELECT count(*) FROM training_activity").fetchone()[0] == 0


def test_saved_combination_remains_editable_after_source_period_changes(setup_training):
    """已有成员仍可重新核对，新规则不拆分或锁住已确认的整堂训练。"""
    client, path = setup_training
    ids = [source(path, "first", 150, -34200, 1620), source(path, "second", 150, -32160, 600)]
    form = whole(ids, [150, 150])
    url = f"{ROUTE}/{uuid4()}"
    assert client.put(url, json=form, headers=headers("initial")).status_code == 200
    assert source(path, "second", 150, -28800, 600) == ids[1]
    updated = {**form, "version": 1, "rpe": 7}
    updated["sources"][1]["source_version"] = 2
    saved = client.put(url, json=updated, headers=headers("edit"))
    assert saved.status_code == 200 and saved.json()["version"] == 2
    assert client.get(url).json()["data"]["rpe"] == 7


def test_activity_day_pagination_keeps_each_date_intact(setup_training):
    """按天分页时，同一天有多条时不分页拆开，普通按条分页接口仍可使用。"""
    client, path = setup_training
    for i in range(3):
        source(path, f"date-new-{i}", 150, None, 23, day="2026-11-22")
    for i in range(2):
        source(path, f"date-old-{i}", 150, None, 23, day=DAY)
    endpoint = "/api/v1/coros/activities"
    top = client.get(endpoint, params={"by_day": True, "limit": 1}).json()
    older = client.get(endpoint, params={"by_day": True, "limit": 1, "offset": 1}).json()
    normal = client.get(endpoint, params={"limit": 1}).json()
    assert top["next_offset"] == 1 and [row["local_date"] for row in top["activities"]] == ["2026-11-22"] * 3
    assert older["next_offset"] is None and [row["local_date"] for row in older["activities"]] == [DAY] * 2
    assert len(normal["activities"]) == 1 and normal["next_offset"] == 1
    assert all("more_days" not in row for row in top["activities"])


def test_activity_period_uses_full_day_even_if_sport_is_filtered(setup_training):
    """08:57 到 09:04 相隔七分钟，筛选掉前一条活动也保持后者在原早上时段。"""
    client, path = setup_training
    source(path, "first", 400, -34200, 1620, kind="strength")
    second_id = source(path, "second", 800, -32160, 1200)
    response = client.get("/api/v1/coros/activities", params={"by_day": True, "kind": "run", "limit": 1})
    assert response.status_code == 200
    rows = response.json()["activities"]
    assert len(rows) == 1 and rows[0]["activity_id"] == second_id
    assert rows[0]["starts_at"] == instant(-32160)  # 09:04，保留真实时刻。
    assert rows[0]["period_starts_at"] == instant(-34200)  # 08:30，沿用前一条显示时段。
    assert rows[0]["display_period"] == "early"


def test_unknown_time_time_overlap_and_stale_source(setup_training):
    """未知恢复留空，过长或重叠的时段拒绝。来源变化后不采用旧表单。"""
    client, path = setup_training
    ids = [source(path, "a", 150, None, 23), source(path, "b", 148, None, 22)]
    form = whole(ids, [150, 150])
    url = f"{ROUTE}/{uuid4()}"
    data = client.post(f"{url}/preview", headers=headers("preview"), json=form).json()
    assert data["session_duration_ms"] is None and data["srpe"] is None
    source(path, "a", 150, 0, 23, metric=95)
    source(path, "b", 148, 120, 22)
    stale = client.put(url, headers=headers("stale"), json=form)
    assert stale.status_code == 409 and stale.json()["code"] == "source_version_conflict"
    form["sources"][0]["source_version"] = 2
    form["sources"][1]["source_version"] = 2
    form["gaps_ms"] = [120000]
    assert client.put(url, headers=headers("too-long"), json=form).status_code == 422
    source(path, "b", 148, 20, 22)
    form["sources"][1]["source_version"] = 3
    form["gaps_ms"] = [None]
    response = client.put(url, headers=headers("overlap"), json=form)
    assert response.status_code == 422 and "重叠" in response.json()["detail"]


def test_preview_does_not_assume_device_gap_is_recovery(setup_training):
    """设备空档保留为参考。未确认时休息和全课时长留空，确认后只计算一次。"""
    client, path = setup_training
    ids = [source(path, "first", 149, 0, 20), source(path, "second", 148, 80, 22)]
    form = whole(ids, [150, 150])
    url = f"{ROUTE}/{uuid4()}"
    draft = client.post(f"{url}/preview", headers=headers("first-preview"), json=form).json()
    assert draft["segments"][1]["device_gap_ms"] == 60_000
    assert draft["segments"][1]["duration_ms"] is None
    assert draft["work_blocks"][0]["recovery_ms"] is None
    assert draft["session_duration_ms"] is None and draft["srpe"] is None
    with connect(path) as db:
        assert db.execute("SELECT count(*) FROM training_activity").fetchone()[0] == 0

    form["gaps_ms"] = [60_000]
    for method, endpoint in ((client.post, f"{url}/preview"), (client.put, url)):
        invalid = method(endpoint, headers=headers("short-duration"), json={**form, "session_duration_ms": 90_000})
        assert invalid.status_code == 422 and "全课时长短于" in invalid.json()["detail"]
    preview = client.post(f"{url}/preview", headers=headers("confirmed-preview"), json=form).json()
    assert preview["session_duration_ms"] == 102_000
    assert preview["work_blocks"][0]["recovery_ms"] == 60_000 and preview["srpe"] == 10.2
    assert client.put(url, headers=headers("confirm"), json=form).status_code == 200
    stored = client.get(url).json()["data"]
    assert all(stored[key] == value for key, value in preview.items())


def test_combined_counts_only_confirmed_running_volume(setup_training):
    """估算取整个跑步来源。确认整课后改用正式跑量，骑行距离从未参与。"""
    client, path = setup_training
    ids = [source(path, "warmup", 800, 0, 200), source(path, "unlabeled", 150, 210, 25),
           source(path, "run", 148, 270, 21), source(path, "bike", 3000, 310, 400, kind="cycling")]
    form = whole(ids, [800, 150, 150, 3000])
    for index, phase in ((0, "warmup"), (1, "unknown"), (3, "recovery")):
        form["sources"][index]["parts"] = [{"phase": phase}]
    form["sources"][3]["parts"][0]["recovery_kind"] = "jog"
    url = f"{ROUTE}/{uuid4()}"
    response = client.post(f"{url}/preview", headers=headers("volume"), json=form)
    assert response.status_code == 200, response.text
    assert response.json()["running_distance_m"] == 150
    assert response.json()["running_distance_complete"] is False
    assert client.put(url, headers=headers("save-volume"), json=form).status_code == 200
    params = {"period_start": DAY, "period_end": DAY}
    partial = client.get("/api/v1/dashboard", params=params).json()
    assert partial["formal_running_m"]["value"] == 150
    assert partial["estimated_running_m"] == {"value": 1098, "known": 1, "total": 1,
                                            "formal_count": 0, "coros_count": 1}
    assert partial["sessions"][0]["estimated_running_m"]["basis"] == "coros"

    form["version"] = 1
    form["sources"][1]["parts"] = [{"phase": "work", "distance_m": 160}]
    assert client.put(url, headers=headers("confirm-volume"), json=form).status_code == 200
    confirmed = client.get("/api/v1/dashboard", params=params).json()
    assert confirmed["formal_running_m"]["value"] == 310
    assert confirmed["estimated_running_m"] == {"value": 310, "known": 1, "total": 1,
                                              "formal_count": 1, "coros_count": 0}
    assert confirmed["sessions"][0]["device_activities"][1]["distance_m"] == 150


def test_simultaneous_groups_and_retry_after_rollback(setup_training):
    """负责落库的任一步骤失败都回滚。并发选择同一来源只有一堂可以生效。"""
    client, path = setup_training
    ids = [source(path, f"s{i}", 150, 180 * i, 22) for i in range(3)]
    left, right = whole(ids[:2], [150, 150]), whole(ids[1:], [150, 150])
    urls = [f"{ROUTE}/{uuid4()}" for _ in range(2)]
    with connect(path) as db:
        db.execute("""CREATE TRIGGER fail_combined BEFORE INSERT ON operation FOR EACH ROW BEGIN IF NEW.action='combined_save' THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='forced failure'; END IF; END""")
    assert client.put(urls[0], json=left, headers=headers("parallel-0")).status_code == 503
    with connect(path) as db:
        assert db.execute("SELECT count(*) FROM activity WHERE source='combined'").fetchone()[0] == 0
        for table in ("training_activity", "intake_draft", "operation"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        db.execute("DROP TRIGGER fail_combined")
    barrier = Barrier(2)

    def post(index):
        """让两个 HTTP 独立请求同时进入确认。"""
        barrier.wait(timeout=5)
        return client.put(urls[index], json=(left, right)[index], headers=headers(f"parallel-{index}"))

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(post, (0, 1)))
    assert sorted(response.status_code for response in responses) == [200, 409]
    with connect(path) as db:
        assert db.execute("SELECT count(*) FROM training_activity").fetchone()[0] == 2
        assert db.execute("SELECT @@foreign_key_checks").fetchone() == (1,)


def test_concurrent_startup_preserves_activity(mysql_config):
    """并发启动和重复迁移不会清空已存在的活动。"""
    path = mysql_config
    migrate(path)
    with connect(path) as db:
        db.execute("INSERT INTO profile(id,version,timezone,safety_state,safety_epoch) VALUES (1,1,'Asia/Shanghai','clear',0)")
        db.execute("INSERT INTO activity(id,profile_id,source) VALUES ('old',1,'manual')")
        db.execute("""INSERT INTO activity_revision(activity_id,version,kind,timezone,local_date,content_hash,data_json)
                       VALUES ('old',1,'manual','Asia/Shanghai',%s,'original','{}')""", (DAY,))
        assert schema_version(db) == SCHEMA_VERSION
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(migrate, [path, path]))
    with connect(path) as db:
        assert schema_version(db) == SCHEMA_VERSION
        assert db.execute("SELECT local_date,content_hash,ends_at FROM activity_revision WHERE activity_id='old'").fetchone() == (DAY, "original", None)
