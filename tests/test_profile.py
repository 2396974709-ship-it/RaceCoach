"""使用真实隔离 MySQL 和本机接口验证档案、成绩、偏好及并发保护。"""

import json
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pymysql
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from racecoach.api.app import create_app
from racecoach.domain.profile import ProfileUpdate
from racecoach.storage import profile
from racecoach.storage.coros import save_connection
from racecoach.storage.database import connect

PATH = "/api/v1/profile"
BASE = "http://127.0.0.1:8765"


@pytest.fixture
def client(mysql_config):
    """每个接口测试从独立的空库开始。"""
    with TestClient(create_app(mysql_config), base_url=BASE) as http:
        yield http


def put(client, version, key=None, **changes):
    """模拟浏览器按栏目更新，重试时传同一提交编号。"""
    return client.put(PATH, json={"base_revision_id": version, **changes},
                      headers={"Origin": BASE, "Idempotency-Key": key or uuid4().hex})


def race(day, ms, distance=800, start="standing"):
    """构造可比较的比赛记录，单位为米及毫秒。"""
    return {"type": "race_time", "id": str(uuid4()), "measured_on": day, "distance_m": distance,
            "time_ms": ms, "start": start, "timing": "electronic", "source": "competition"}


def test_records(client):
    """历史最好、最近实测和不同起跑条件分别展示，更新或移除后重算。"""
    initial = client.get(PATH).json()
    assert initial["version"] == 0 and not initial["data"]["references"]
    best, latest = race("2024-05-01", 117000), race("2025-04-01", 118321)
    times = [best, latest, race("2025-05-01", 112000, start="flying"), race("2024-03-01", 5000000, 21097.5)]
    strength = {"type": "strength_1rm", "id": str(uuid4()), "measured_on": "2025-04-02",
                "exercise_key": "squat", "weight_g": 112500}
    assert put(client, 0, references=[*times, strength]).status_code == 200
    data = client.get(PATH).json()
    assert len(data["results"]) == 3 and data["data"]["references"][-1] == strength
    assert {"best_id": best["id"], "latest_id": latest["id"], "count": 2} in data["results"]
    assert put(client, 1, references=[latest]).is_success
    assert client.get(PATH).json()["results"][0]["best_id"] == latest["id"]
    assert put(client, 2, references=[latest, dict(latest, id=str(uuid4()))]).status_code == 422
    assert put(client, 2, references=[]).is_success
    assert not client.get(PATH).json()["results"]


def test_schedule_and_conflicts(client):
    """同日多时段可选，开启双练与否互不影响。重复提交沿用回执，过期页面不能覆盖。"""
    prefs = {"availability": [{"weekday": 1, "from": "18:00", "to": "19:30"},
                              {"weekday": 1, "from": "07:00", "to": "08:00"}],
             "days_off": [6], "max_days": 4, "venues": ["track", "road"], "easy_pace_ms_per_km": 285000}
    first = put(client, 0, "one", preferences=prefs)
    assert first.is_success and put(client, 0, "one", preferences=prefs).json() == first.json()
    assert put(client, 0, "one", preferences={}).status_code == 409
    assert put(client, 0, personal={"height_cm": 178}).status_code == 409
    assert put(client, 1, training={"status": "returning", "returned_on": "2025-01-01"}).is_success
    stored = client.get(PATH).json()["data"]["preferences"]
    assert stored["availability"][0]["from"] == "07:00" and not stored["allow_double"]
    assert client.put(PATH, json={}).status_code == 403
    assert put(client, 2, safety_state="clear").status_code == 422
    assert put(client, 2, personal={"birth_year": 9999}).status_code == 422
    assert put(client, 2, training={"status": "regular", "returned_on": "2025-01-01"}).status_code == 422
    assert client.get(PATH).json()["version"] == 2


@pytest.mark.parametrize("bad", [
    {"preferences": {"availability": [{"weekday": 1, "from": "07:00", "to": "08:00"}] * 2}},
    {"preferences": {"availability": [{"weekday": 2, "from": "18:00", "to": "16:00"}]}},
    {"preferences": {"days_off": [1], "availability": [{"weekday": 1, "from": "17:00", "to": "18:00"}]}},
    {"preferences": {"max_days": 8}}, {"preferences": {"venues": ["stadium"]}},
    {"personal": {"weight_g": True}}, {"references": [race("2025-02-29", 30000)]},
    {"references": [race("2025-01-02", 0)]}, {"references": [race("2025-01-01", 10000, 30)]},
    {"references": [{"type": "strength_1rm", "exercise_key": "other", "weight_g": 5000,
                     "measured_on": "2025-05-01", "id": str(uuid4())}]},
])
def test_bad_fields(bad):
    """拒绝错误距离、日期、动作、单位或重叠时段。"""
    with pytest.raises(ValidationError):
        ProfileUpdate.model_validate_json(json.dumps({"base_revision_id": 1, **bad}))


def test_coros_and_safety(client, mysql_config):
    """只展示当前高驰可确认字段。编辑档案不能覆盖暂停状态或泄露账号资料。"""
    text = "Height: 178 cm\nWeight: 65.5 kg\nBirthday: 2000-01-01 (Age: 24)\nGender: Male\nNickname: Secret"
    snapshot = {"account_ref": "account", "issuer": "test", "fetched_at": "2025-01-01",
                "data": {"text": [json.dumps(text)]}}
    save_connection(mysql_config, "account", "test", snapshot)
    page = client.get(PATH).json()
    assert page["suggestions"] == {"weight_g": 65500, "height_cm": 178, "birth_year": 2000, "sex": "male"}
    assert "Secret" not in str(page)
    with connect(mysql_config) as db:
        db.execute("UPDATE profile SET safety_state='paused', safety_epoch=1,version=version+1")
    assert put(client, page["version"], personal={"height_cm": 180}).status_code == 409
    assert put(client, page["version"] + 1, personal={"height_cm": 180}).is_success
    with connect(mysql_config) as db:
        state, raw = db.execute("SELECT safety_state,coros_profile_json FROM profile").fetchone()
        assert state == "paused" and json.loads(raw) == snapshot
    assert client.get(PATH).json()["data"]["personal"]["height_cm"] == 180
    # 更换高驰账号只替换可用的建议值，已由本人确认的信息仍属于本机运动员。
    save_connection(mysql_config, "other", "next", dict(snapshot, account_ref="other", data={"text": ["Height: 171 cm"]}))
    after = client.get(PATH).json()
    assert after["suggestions"] == {"height_cm": 171}
    assert after["data"]["personal"]["height_cm"] == 180


def test_goal_filter(client, mysql_config):
    """只在唯一目标下推荐仍在准备的项目，且主项排在兼项之前。"""
    assert put(client, 0, personal={}).is_success
    with connect(mysql_config) as db:
        db.execute("INSERT INTO race_goal(id,profile_id,primary_event_m) VALUES ('race',1,800),('old',1,5000)")
        db.execute("""INSERT INTO race_entry(id,goal_id,event_m,stage,local_date,seq_in_day,status)
                      VALUES ('a','race',1500,'heat','2030-01-01',1,'scheduled'),
                             ('b','race',800,'heat','2030-01-02',1,'scheduled'),
                             ('c','race',800,'final','2030-01-03',1,'pending_qualification'),
                             ('d','race',3000,'single','2030-01-04',1,'withdrawn'),
                             ('e','old',5000,'single','2025-01-01',1,'completed')""")
    assert client.get(PATH).json()["events"] == [800, 1500]
    with connect(mysql_config) as db:
        db.execute("UPDATE race_entry SET status='scheduled',local_date='2030-02-01' WHERE id='e'")
    assert client.get(PATH).json()["events"] == []


def test_form_guard(client):
    """缺少提交编号、超大请求、错误类型或越权字段都不能建立档案。"""
    headers = {"Origin": BASE, "Idempotency-Key": "first"}
    assert client.put(PATH, headers={"Origin": BASE}, json={}).status_code == 422
    assert client.put(PATH, headers=headers, content=b"{}").status_code == 415
    assert client.put(PATH, headers=headers, json={"references": "a" * 262144}).status_code == 413
    assert put(client, 0, coros_profile={}).status_code == 422
    assert put(client, 0, timezone="UTC").status_code == 422
    assert client.get(PATH).json()["version"] == 0


def test_concurrent_and_rollback(client, mysql_config, monkeypatch):
    """两个写入者仅一人成功；写回执失败时档案版本和内容一起回滚。"""
    def save(year):
        """两个页面都看到初始版本。"""
        return put(client, 0, personal={"birth_year": year}).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(save, (1999, 2001))) == [200, 409]
    before = client.get(PATH).json()

    def fail(*args):
        """模拟最后写入操作回执时连接中断。"""
        raise pymysql.OperationalError()

    monkeypatch.setattr(profile, "_record_operation", fail)
    assert put(client, 1, personal={}).status_code == 503
    assert client.get(PATH).json() == before


def test_optional_planning_inputs(client):
    """不完整也能保存。恢复日期按状态要求，零年限、拒绝双练和没有成绩均可正常使用。"""
    page = client.get(PATH).json()
    assert len(page["planning_gaps"]["basic"]) == 4
    assert len(page["planning_gaps"]["schedule"]) == 2
    assert page["default_afternoons"] == list(range(1, 8))
    assert put(client, 0, personal={"sex": "female", "birth_year": 1998},
               training={"experience_months": 0, "status": "returning"},
               preferences={"allow_double": False, "venues": ["hill"], "days_off": [2]}).is_success
    page = client.get(PATH).json()
    assert page["planning_gaps"] == {"basic": ["恢复训练日期"], "schedule": []}
    assert page["default_afternoons"] == [1, 3, 4, 5, 6, 7]
    assert page["data"]["preferences"]["availability"] == []
    assert put(client, 1, training={"experience_months": 0, "status": "regular"},
               preferences={"allow_double": True, "venues": ["track"],
                            "availability": [{"weekday": 2, "from": "15:00", "to": "16:00"}]}).is_success
    assert client.get(PATH).json()["planning_gaps"] == {"basic": [], "schedule": []}
    assert client.get(PATH).json()["default_afternoons"] == []


def test_all_days_off(client):
    """明确整周休息时不能用默认下午覆盖用户选择。"""
    assert put(client, 0, preferences={"days_off": list(range(1, 8))}).is_success
    page = client.get(PATH).json()
    assert not page["default_afternoons"]
    assert "可训练时间（整周均不可训练）" in page["planning_gaps"]["schedule"]


def test_separate_results(client):
    """旧表单无类别时视作实测。更快的历史成绩或更新的估计不能改变实测统计。"""
    actual = race("2025-01-02", 123000)
    pb = dict(race("2024-02-03", 110000), category="pb")
    estimate = dict(race("2025-06-03", 120000), category="estimate", source="unknown",
                    start="unknown", timing="unknown")
    assert put(client, 0, references=[actual, pb, estimate]).is_success
    page = client.get(PATH).json()
    assert page["results"] == [{"best_id": actual["id"], "latest_id": actual["id"], "count": 1}]
    assert [r["category"] for r in page["data"]["references"]] == ["measured", "pb", "estimate"]
    assert put(client, 1, references=[dict(estimate, timing="manual")]).status_code == 422
    assert put(client, 1, references=[dict(estimate, category="forecast")]).status_code == 422
    # 只知道自估用时的调用方不需要编造计时、起跑或比赛来源。
    minimal = {k: v for k, v in estimate.items() if k not in {"source", "start", "timing"}}
    assert put(client, 1, references=[pb, minimal]).is_success
    assert not client.get(PATH).json()["results"]


def test_stage_compatibility(client):
    """旧版训练表单未传阶段时保留新值，显式置空才删除。"""
    assert put(client, 0, training={"recent_stage": "base", "stage_duration": "3plus"}).status_code == 200
    assert put(client, 1, training={"status": "regular"}).status_code == 200
    training = client.get(PATH).json()["data"]["training"]
    assert training["recent_stage"] == "base" and training["stage_duration"] == "3plus"
    assert put(client, 2, training={"recent_stage": None, "stage_duration": None}).status_code == 200
    assert client.get(PATH).json()["data"]["training"]["recent_stage"] is None
