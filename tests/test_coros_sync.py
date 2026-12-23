"""使用模拟高驰接口和独立 MySQL 库，验证同步、明细补查和错误处理。"""

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient

from racecoach.api.app import create_app
from racecoach.application import coros_auth, coros_sync
from racecoach.domain.coros_data import activity_page, fitness_data, parse_laps, select_laps, training_load_data
from racecoach.storage.coros import save_connection
from racecoach.storage.database import connect

BASE = "http://127.0.0.1:8765"
ISSUER = "https://mcpcn.coros.com"
ACCESS, REFRESH = "secret-test-access", "secret-test-refresh"
ZONE = ZoneInfo("Asia/Shanghai")
DAY = datetime.now(ZONE).date() - timedelta(days=3)
START = datetime.combine(DAY, datetime.min.time(), ZONE).replace(hour=18)


def text(value):
    """把一段测试文本包装成高驰通常返回的文本块格式。"""
    return {"content": [{"type": "text", "text": value}]}


class Credentials:
    """为同步测试模拟保存的令牌及其续期状态。"""
    def __init__(self, expired=False):
        """创建有效或临近续期的模拟凭据，供不同场景选择。"""
        self.values = {
            "access_token": ACCESS, "refresh_token": REFRESH, "client_id": "test-client",
            "issuer": ISSUER, "expires_at": 0 if expired else None,
        }

    def read(self, _):
        """返回测试当前持有的凭据。"""
        return self.values

    def save(self, _, values):
        """保留同步过程中换取的新令牌，供测试核对轮换结果。"""
        self.values = values


class FakeCoros:
    """模拟高驰的活动、分圈、评估及错误响应，并记录请求参数。"""
    def __init__(self):
        """初始化活动样本和可按用例打开的错误开关。"""
        self.calls = []
        self.distance = "1.20"
        self.network_error = False
        self.refuse_refresh = False
        self.empty = False
        self.deny_once = False
        self.fail_fitness = False
        self.truncate = False
        self.truncate_day = False
        self.fail_activity_from = None
        self.missing_id = False
        self.unlisted = None
        self.broken = None
        self.list_failed = False

    def __call__(self, request):
        """按查询名称和当前测试场景返回相应的高驰模拟响应。"""
        if self.network_error:
            raise httpx.ConnectError("secret-text-not-for-output", request=request)
        if request.url.path == "/oauth2/token":
            self.calls.append(("refresh", {}))
            assert "secret-test-refresh" in request.content.decode()
            if self.refuse_refresh:
                return httpx.Response(400, json={"error":"invalid_grant"})
            return httpx.Response(200, json={"access_token":"rotated-test-access",
                                             "refresh_token":"rotated-test-refresh", "expires_in":600})
        payload = json.loads(request.content)
        method = payload["method"]
        if self.deny_once:
            self.deny_once = False
            return httpx.Response(401, json={})
        if method == "initialize":
            return httpx.Response(200, json={"id":payload["id"],"result":{"protocolVersion":"2025-06-18"}})
        if method == "tools/list":
            if self.list_failed:
                return httpx.Response(503)
            names = ["querySportRecords", "queryActivitySummary", "queryActivityLapData", "queryEvoLab"]
            tools = [{"name": n} for n in names if n != self.unlisted]
            return httpx.Response(200, json={"id": payload["id"], "result": {"tools": tools}})
        name, args = payload["params"]["name"], payload["params"]["arguments"]
        self.calls.append((name, args))
        if name == self.broken:
            return httpx.Response(200, json={"id": payload["id"], "error": {
                "code": -32602, "message": "Unknown tool: secret-text-not-for-output"}})
        if name == "querySportRecords":
            in_window = args["startDate"] <= DAY.strftime("%Y%m%d") <= args["endDate"]
            if args["startDate"] == self.fail_activity_from:
                return httpx.Response(502)
            if self.truncate_day or (self.truncate and args["startDate"] != args["endDate"]):
                result = {"structuredContent":{"records":[], "hasMore":True}}
            elif self.empty or not in_window:
                result = text("Sport Records (0 records)")
            else:
                label = "" if self.missing_id else "labelId: activity-1 | "
                result = text(
                    f"Sport Records — example (1 records) 1. Track Run — {DAY} "
                    f"Duration: 0:10:00 | Distance: {self.distance} km | Average Pace: 8:20 /km "
                    f"{label}sportType: 100 | startTimestamp: {int(START.timestamp())} | endTimestamp: {int(START.timestamp()) + 620}"
                )
        elif name == "queryActivitySummary":
            assert args == {"labelId":"activity-1","sportType":100}
            result = text("Workout Time: 10:00 | Training Load: 28 | Average Heart Rate: 145 bpm | Maximum Heart Rate: 167 bpm")
        elif name == "queryActivityLapData":
            result = {"structuredContent":{"lapGroups":[{"laps":[
                {"lapIndex":1,"distance":120000,"time":600,"avgHr":145,"maxHr":167},
            ]}]}}
        elif name == "queryEvoLab" and args == {"section": "overview"}:
            if self.fail_fitness:
                return httpx.Response(503)
            result = text("No data") if self.empty else text(
                "Fitness Assessment | Threshold Pace: 4:05 /km | 5K: 20:00 | "
                "10K: 43:00 | Half Marathon: 1:35:00 | Marathon: 3:25:00"
            )
        else:
            assert name == "queryEvoLab" and args == {"section": "trainingLoad", "days": 7}
            result = text("Training Load: 102") if not self.empty else text("No data")
        return httpx.Response(200, json={"id":payload["id"],"result":result})


@pytest.fixture
def sync_setup(monkeypatch, mysql_config):
    """启动临时数据库里的应用，注入模拟高驰和凭据，并登记一个测试账号。"""
    credentials, remote = Credentials(), FakeCoros()
    monkeypatch.setattr(coros_auth, "WindowsCredentialStore", lambda: credentials)
    monkeypatch.setattr(coros_sync, "open_client",
                        lambda **kwargs: httpx.Client(transport=httpx.MockTransport(remote)))
    path = mysql_config
    app = create_app(path)
    save_connection(path, "test-account", "test-ref", {"issuer": ISSUER, "fetched_at": "2026-01-01T00:00:00.000Z"})
    return path, app, remote, credentials


def request_sync(client, key="first", start=DAY, end=DAY):
    """通过本机接口提交指定日期的同步，并取回任务结果。"""
    result = client.post("/api/v1/coros/sync", json={"start_date":str(start),"end_date":str(end)},
                         headers={"Origin":BASE,"Idempotency-Key":key})
    assert result.status_code == 202, result.json()
    job = client.get(f"/api/v1/jobs/{result.json()['job_id']}").json()
    return job


def test_sync_persists_activities_laps_predictions_and_load(sync_setup):
    """验证一次同步把不同种类的数据写入相应位置，令牌只在凭据存储内。"""
    path, app, remote, _ = sync_setup
    with TestClient(app, base_url=BASE) as client:
        assert client.get("/api/v1/coros/activities").json() == {"activities": [], "next_offset": None}
        result = request_sync(client)
        assert result["state"] == "succeeded" and result["result"]["outcome"] == "success"
        page = client.get("/api/v1/coros/activities").json()
        activity_id = page["activities"][0]["activity_id"]
        lap = client.get(f"/api/v1/training/coros/{activity_id}").json()["segments"][0]
        assert lap["distance_m"] == 1200 and lap["max_heart_rate_bpm"] == 167
        activity = page["activities"][0]
        assert activity["local_date"] == str(DAY) and activity["source"] == "coros" and page["next_offset"] is None
        assert (activity["distance_m"], activity["duration_ms"], activity["training_load"]) == (1200, 600000, 28)
        assert (activity["average_heart_rate_bpm"], activity["max_heart_rate_bpm"]) == (145, 167)
        assert datetime.fromisoformat(activity["starts_at"]) == START
        assert datetime.fromisoformat(activity["ends_at"]) == START + timedelta(seconds=620)
        visible = client.get("/api/v1/coros/fitness").json()
        assert len(visible["fitness"]["data"]["predictions"]) == 4
        assert visible["training_load"]["data"]["training_load"] == 102
    with connect(path) as db:
        row = db.execute("""
            SELECT local_date,distance_m,duration_ms,data_json FROM activity_revision JOIN activity
            ON activity.id=activity_revision.activity_id WHERE activity.source='coros'
        """).fetchone()
        assert row[:3] == (str(DAY), 1200, 600000)
        detail = json.loads(row[3])
        assert detail["coros_training_load"] == 28 and detail["segments"][0]["distance_m"] == 1200
        assert db.execute("SELECT count(*) FROM coros_fitness_snapshot").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM sync_state WHERE last_complete_at IS NOT NULL").fetchone() == (3,)
        dump = [db.execute(f"SELECT * FROM {table}").fetchall() for (table,) in db.execute("SHOW TABLES")]
        assert ACCESS not in str(dump) and REFRESH not in str(dump)
        assert db.execute("SELECT @@foreign_key_checks").fetchone() == (1,)
    assert ("queryEvoLab", {"section":"trainingLoad", "days":7}) in remote.calls


def test_sync_idempotency_and_source_revisions(sync_setup):
    """验证同一提交可找回原任务，同一活动变化时新增版本。"""
    path, app, remote, _ = sync_setup
    with TestClient(app, base_url=BASE) as client:
        first = request_sync(client)
        call_count = len(remote.calls)
        assert request_sync(client)["job_id"] == first["job_id"]
        assert len(remote.calls) == call_count
        denied = client.post("/api/v1/coros/sync", json={}, headers={"Origin":BASE,"Idempotency-Key":"first"})
        assert denied.status_code == 409
        assert request_sync(client, "again")["result"]["streams"]["activities"]["unchanged"] == 1
        assert len([name for name, _ in remote.calls if name=="queryActivityLapData"]) == 1
        remote.distance = "1.50"
        assert request_sync(client, "changed")["result"]["streams"]["activities"]["updated"] == 1
        current = client.get("/api/v1/coros/activities").json()["activities"]
        assert [row["distance_m"] for row in current] == [1500]
    with connect(path) as db:
        assert db.execute("SELECT count(*) FROM activity").fetchone() == (1,)
        assert db.execute("SELECT version,distance_m FROM activity_revision ORDER BY version").fetchall() == [(1,1200),(2,1500)]
        assert db.execute("SELECT count(*) FROM coros_fitness_snapshot").fetchone() == (2,)


def test_activities_page_and_job_are_limited_to_current_coros_account(sync_setup):
    """验证分页和筛选覆盖全量数据，活动及任务只对当前绑定可见。"""
    path, app, _, _ = sync_setup
    with TestClient(app, base_url=BASE) as client:
        job = request_sync(client)
        with connect(path) as db:
            for index in range(50):
                identity = f"extra-{index}"
                db.execute("""
                    INSERT INTO activity(id, profile_id, source, account_ref, external_id)
                    VALUES (%s, 1, 'coros', 'test-account', %s)
                """, (identity, identity))
                db.execute("""
                    INSERT INTO activity_revision(activity_id,version,kind,timezone,local_date,content_hash,data_json)
                    VALUES (%s,1,'source','Asia/Shanghai',%s,'hash',%s)
                """, (identity, str(DAY - timedelta(days=10)),
                      json.dumps({"kind": "cycling"} if index < 11 else {})))
        first = client.get("/api/v1/coros/activities").json()
        assert len(first["activities"]) == 50 and first["next_offset"] == 50
        assert first["activities"][0]["local_date"] == str(DAY)
        second = client.get("/api/v1/coros/activities?offset=50").json()
        assert len(second["activities"]) == 1 and second["next_offset"] is None
        filtered = client.get("/api/v1/coros/activities?kind=cycling&limit=10").json()
        assert [row["kind"] for row in filtered["activities"]] == ["cycling"] * 10
        assert filtered["next_offset"] == 10
        filtered_next = client.get("/api/v1/coros/activities?kind=cycling&limit=10&offset=10").json()
        assert len(filtered_next["activities"]) == 1 and filtered_next["next_offset"] is None
        recent = client.get("/api/v1/coros/activities?days=7").json()
        assert [row["kind"] for row in recent["activities"]] == ["run"]
        assert client.get("/api/v1/coros/activities?kind=cycling&days=7").json()["activities"] == []
        assert client.get("/api/v1/coros/activities?kind=invalid").status_code == 422
        assert client.get("/api/v1/coros/activities?offset=-1").status_code == 422

        save_connection(path, "another-account", "another-ref", {"issuer": ISSUER, "fetched_at": "2026-01-01T00:00:00.000Z"})
        assert client.get("/api/v1/coros/activities").json() == {"activities": [], "next_offset": None}
        assert client.get(f"/api/v1/jobs/{job['job_id']}").status_code == 404


def test_job_poll_ends_if_sync_was_interrupted(sync_setup, monkeypatch):
    """验证任务过期后，页面查询能收到终止等待的结果。"""
    path, app, _, _ = sync_setup
    monkeypatch.setattr(coros_sync.CorosSync, "run", lambda self, job_id: None)
    with TestClient(app, base_url=BASE) as client:
        job = request_sync(client)
        assert job["state"] == "queued"
        with connect(path) as db:
            db.execute("UPDATE job SET deadline_at='2000-01-01T00:00:00.000Z' WHERE id=%s", (job["job_id"],))
        stopped = client.get(f"/api/v1/jobs/{job['job_id']}").json()
        assert stopped["state"] == "failed" and stopped["result"]["code"] == "sync_interrupted"


@pytest.mark.parametrize("expires_first", [True, False])
def test_expired_or_rejected_access_is_refreshed_only_once(sync_setup, expires_first):
    """验证已过期令牌和首次被拒绝的令牌都只触发一次续期。"""
    _, app, remote, credentials = sync_setup
    if expires_first:
        credentials.values["expires_at"] = 0
    else:
        remote.deny_once = True
    with TestClient(app, base_url=BASE) as client:
        assert request_sync(client)["state"] == "succeeded"
    assert credentials.values["refresh_token"] == "rotated-test-refresh"
    assert [name for name, _ in remote.calls].count("refresh") == 1


def test_invalid_refresh_requires_reconnection_and_writes_no_records(sync_setup):
    """验证续期失效后提示重连，本次不写入活动或同步进度。"""
    path, app, remote, credentials = sync_setup
    credentials.values["expires_at"] = 0
    remote.refuse_refresh = True
    with TestClient(app, base_url=BASE) as client:
        result = request_sync(client)
        assert result["state"] == "failed"
        assert result["result"]["streams"]["activities"]["code"] == "coros_reconnect_required"
    with connect(path) as db:
        assert not db.execute("SELECT 1 FROM activity").fetchone()
        assert not db.execute("SELECT 1 FROM sync_state").fetchone()


def test_network_failure_and_empty_data_do_not_overwrite_old_records(sync_setup):
    """验证网络中断或空响应时仍保留此前有效的活动及评估。"""
    path, app, remote, _ = sync_setup
    with TestClient(app, base_url=BASE) as client:
        assert request_sync(client)["state"] == "succeeded"
        remote.network_error = True
        result = request_sync(client, "network")
        assert result["state"] == "failed"
        assert result["result"]["streams"]["activities"]["code"] == "coros_network_error"
        assert "secret-text" not in json.dumps(result)
        remote.network_error = False
        remote.empty = True
        result = request_sync(client, "empty")
        assert result["state"] == "succeeded"
        assert result["result"]["streams"]["activities"]["status"] == "empty"
        assert result["result"]["streams"]["fitness"]["status"] == "empty"
    with connect(path) as db:
        assert db.execute("SELECT count(*) FROM activity").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM coros_fitness_snapshot").fetchone() == (2,)


def test_range_is_split_and_other_streams_survive_partial_failure(sync_setup):
    """验证拆分日期后可继续入库，单项评估失败也能保留其他结果。"""
    path, app, remote, _ = sync_setup
    remote.truncate = True
    remote.fail_fitness = True
    with TestClient(app, base_url=BASE) as client:
        current = request_sync(client, start=DAY-timedelta(days=1), end=DAY)
    assert current["state"] == "succeeded" and current["result"]["outcome"] == "partial"
    assert current["result"]["streams"]["fitness"]["code"] == "coros_upstream_error"
    assert len([name for name, _ in remote.calls if name == "querySportRecords"]) == 3
    with connect(path) as db:
        assert db.execute("SELECT count(*) FROM activity").fetchone() == (1,)
        assert db.execute("SELECT stream FROM coros_fitness_snapshot").fetchall() == [("training_load",)]


def test_guard_and_date_validation(sync_setup):
    """验证外站提交、缺提交编号和不完整日期都在查询高驰前被拒绝。"""
    _, app, remote, _ = sync_setup
    with TestClient(app, base_url=BASE) as client:
        assert client.post("/api/v1/coros/sync", json={}, headers={"Origin":"https://example.com"}).status_code == 403
        assert client.post("/api/v1/coros/sync", json={}, headers={"Origin":BASE}).status_code == 422
        assert client.post("/api/v1/coros/sync", json={"start_date":str(DAY)},
                           headers={"Origin":BASE,"Idempotency-Key":"invalid"}).status_code == 422
        assert remote.calls == []


def test_incomplete_range_is_resumed_from_next_unfinished_day(sync_setup):
    """验证前一批保留、失败日期未记作完成，下次从该日继续。"""
    path, app, remote, _ = sync_setup
    start = DAY - timedelta(days=7)
    remote.fail_activity_from = DAY.strftime("%Y%m%d")
    with TestClient(app, base_url=BASE) as client:
        failure = request_sync(client, start=start, end=DAY)
        assert failure["result"]["streams"]["activities"]["status"] == "failed"
        with connect(path) as db:
            watermark, pending = db.execute(
                "SELECT last_complete_at,query_checkpoint FROM sync_state WHERE stream='activities_backfill'"
            ).fetchone()
            assert watermark is None
            assert json.loads(pending)["next_date"] == str(DAY)
        remote.fail_activity_from = None
        remote.calls.clear()
        success = request_sync(client, "resumed", start, DAY)
        assert success["result"]["streams"]["activities"]["new"] == 1
        queried = [args for name, args in remote.calls if name == "querySportRecords"]
        assert queried == [{"startDate":DAY.strftime("%Y%m%d"),"endDate":DAY.strftime("%Y%m%d"),"limit":20}]


def test_truncated_single_day_does_not_mark_activity_stream_complete(sync_setup):
    """验证最小日期范围仍被截断时，程序不推进成功位置。"""
    path, app, remote, _ = sync_setup
    remote.truncate_day = True
    with TestClient(app, base_url=BASE) as client:
        result = request_sync(client)
    assert result["result"]["streams"]["activities"]["code"] == "coros_activity_truncated"
    with connect(path) as db:
        assert not db.execute("SELECT 1 FROM sync_state WHERE stream='activities_backfill'").fetchone()


def test_unknown_activity_id_becomes_unidentified_and_missing_units_are_not_guessed():
    """验证缺编号的活动单独返回，配速单位不明时保持空值。"""
    payload = text(f"Sport Records (1 records) 1. Run — {DAY} Duration: 10:00 | Distance: 1.2 km")
    result = activity_page(payload, ZONE)
    assert result.count == 1 and not result.records and len(result.unidentified) == 1
    metrics = fitness_data(text("Fitness Assessment | Threshold Pace: 4:20 | Recovery zone: 5:00–6:00"))
    assert metrics["threshold_pace_ms_per_km"] is None
    assert metrics["recovery_pace_fastest_ms_per_km"] is None
    assert parse_laps(text("No lap section")) is None


def test_fitness_keeps_both_bounds_of_an_explicit_recovery_pace_range():
    """验证积极恢复区同时保存快慢两端，单位不明或不一致时不生成区间。"""
    data = fitness_data(text("Fitness Assessment | Recovery zone: 6:00–5:00 /km"))
    assert data["recovery_pace_fastest_ms_per_km"] == 300000
    assert data["pace_zones"] == [{
        "name": "积极恢复区", "fastest_ms_per_km": 300000, "slowest_ms_per_km": 360000,
    }]
    for zone in ("5:00–6:00", "5:00 /km–6:00 /mi"):
        unknown = fitness_data(text(f"Fitness Assessment | Recovery zone: {zone}"))
        assert unknown["recovery_pace_fastest_ms_per_km"] is None
        assert "pace_zones" not in unknown


def test_unknown_activity_id_is_saved_only_as_pending_confirmation(sync_setup):
    """验证缺编号活动只写入一份待核对草稿，重复同步也不会建成正式活动。"""
    path, app, remote, _ = sync_setup
    remote.missing_id = True
    with TestClient(app, base_url=BASE) as client:
        result = request_sync(client)["result"]
        assert result["outcome"] == "partial" and result["streams"]["activities"]["unidentified"] == 1
        request_sync(client, "same-record")
    with connect(path) as db:
        assert not db.execute("SELECT 1 FROM activity").fetchone()
        assert db.execute("SELECT state FROM intake_draft").fetchall() == [("open",)]


def test_first_default_checks_twelve_weeks_then_overlaps_seven_days(sync_setup):
    """验证首次默认覆盖 84 天，之后重查最近已覆盖的 7 天。"""
    _, app, remote, _ = sync_setup
    today = datetime.now(ZONE).date()
    with TestClient(app, base_url=BASE) as client:
        for key in ("initial-default", "backfill", "incremental"):
            remote.calls.clear()
            headers = {"Origin": BASE, "Idempotency-Key": key}
            accepted = client.post("/api/v1/coros/sync", json={"backfill": key == "backfill"}, headers=headers)
            assert accepted.status_code == 202
            queried = [args for name, args in remote.calls if name == "querySportRecords"]
            assert len(queried) == (12 if key != "incremental" else 1)
            assert queried[-1]["endDate"] == today.strftime("%Y%m%d")
            start = today - timedelta(days=83 if key != "incremental" else 6)
            assert queried[0]["startDate"] == start.strftime("%Y%m%d")


def test_alternative_laps_and_load_metrics_are_kept_separate():
    """验证不能唯一选定的分圈分别保留，短期负荷、长期负荷与总量不混用。"""
    laps = [{"lapIndex":1,"distance":100000,"time":360.41}]
    result = {"structuredContent":{"lapGroups":[{"laps":laps},{"laps":laps}]}}
    groups = parse_laps(result)
    assert groups[0][0]["duration_ms"] == 360410 and groups[0][0]["distance_m"] == 1000
    assert len(groups) == 1 and select_laps(groups, 1000) == groups[0]
    distinct = parse_laps({"structuredContent": {"lapGroups": [
        {"laps": laps}, {"laps": [{"lapIndex": 1, "distance": 100000, "time": 350}]},
    ]}})
    assert len(distinct) == 2 and select_laps(distinct, 1000) is None
    data = training_load_data(text("Training Load Assessment | Short-term Load: 75 | Long-term Load: 60 | Load Ratio: 1.25"))
    assert data["short_term_load"] == 75 and data["long_term_load"] == 60 and data["load_ratio"] == 1.25
    assert data["training_load"] is None

@pytest.mark.parametrize("broken,missing,kept", [
    ("queryActivitySummary", "summary", "segments"),
    ("queryActivityLapData", "laps", "coros_training_load"),
])
def test_partial_detail_retries_without_duplicate_activity(sync_setup, broken, missing, kept):
    """一项失败保留另一项，错误报告只显示工具和错误码，补查后复用活动编号。"""
    path, app, remote, _ = sync_setup
    remote.broken = broken
    with TestClient(app, base_url=BASE) as client:
        result = request_sync(client)["result"]
        assert result["outcome"] == "partial" and "secret-text" not in str(result)
        section = result["streams"]["activities"]
        assert section["detail_missing"] == 1
        assert broken in section["message"] and "-32602" in section["message"]
        with connect(path) as db:
            data = json.loads(db.execute("SELECT data_json FROM activity_revision").fetchone()[0])
        assert data[kept] and data["missing_details"] == [missing]
        remote.broken = None
        assert request_sync(client, "repair")["result"]["streams"]["activities"]["updated"] == 1
        assert request_sync(client, "again")["result"]["streams"]["activities"]["unchanged"] == 1
    with connect(path) as db:
        rows = db.execute("SELECT activity_id,data_json FROM activity_revision ORDER BY version").fetchall()
    assert len(rows) == 2 and rows[0][0] == rows[1][0]
    repaired = json.loads(rows[1][1])
    assert repaired["detail_status"] == "ok" and "missing_details" not in repaired
    assert repaired["coros_training_load"] == 28 and repaired["segments"]


def test_missing_tool_and_unavailable_catalog(sync_setup):
    """目录已明确移除的工具不再重复调用，目录本身不可用时仍可直接查询。"""
    _, app, remote, _ = sync_setup
    remote.unlisted = "queryActivitySummary"
    with TestClient(app, base_url=BASE) as client:
        result = request_sync(client)["result"]
        assert remote.unlisted in result["streams"]["activities"]["message"]
        assert remote.unlisted not in [name for name, _ in remote.calls]
        assert result["streams"]["fitness"]["status"] == "ok"
        remote.list_failed = True
        assert request_sync(client, "fallback")["result"]["outcome"] == "success"


def test_evolab_latest_day_and_activity_metrics():
    """七日负荷取最新日期的同一组数值，同时识别新版活动摘要中的爬升字段。"""
    result = training_load_data(text("Training Load Assessment\n2026-12-13\nShort-Term Load: 100\n"
                                     "Load Ratio: 1.2\n2026-12-15\nShort-Term Load: 90\n"
                                     "2026-12-14\nShort-Term Load: 80"))
    assert result["observed_date"] == "2026-12-15"
    assert result["short_term_load"] == 90 and result["load_ratio"] is None
    metrics, done = coros_sync.detail_data(text("Elevation Gain / Loss: 20 m / 15 m"))
    assert done and metrics["elevation_gain_m"] == 20
    with pytest.raises(coros_sync.CorosFormatError):
        coros_sync.detail_data(text("No data"))
