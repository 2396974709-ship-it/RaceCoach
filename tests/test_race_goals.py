"""用独立 MySQL 库检查目标管理、比赛顺序、档案联动和事务保护。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

import pymysql
import pytest
from fastapi.testclient import TestClient

from racecoach.api.app import create_app
from racecoach.storage import race_goals
from racecoach.storage.database import connect

URL = "/api/v1/race-goals"
BASE = "http://127.0.0.1:8765"


@pytest.fixture
def client(mysql_config, monkeypatch):
    """固定在上海时间 2030-04-10 早上 8 点，避免日期边界随执行时间变化。"""
    def now():
        """用当地今天与未来比赛校验完赛状态。"""
        return datetime(2030, 4, 10, tzinfo=ZoneInfo("UTC"))

    monkeypatch.setattr(race_goals, "now_utc", now)
    with TestClient(create_app(mysql_config), base_url=BASE) as http:
        yield http


def entry(event=800, day="2030-04-11", stage="single", **kwargs):
    """生成一场比赛，允许覆盖开跑时间、状态和目标用时。"""
    return dict(event_m=event, local_date=day, stage=stage, **kwargs)


def save(client, rows, goal=None, primary=None, key=None):
    """模拟页面提交，修改时保留原编号、版本和同日顺序。"""
    data = {"entries": [{k: v for k, v in r.items() if k != "seq_in_day"} for r in rows],
            "primary_event_m": primary}
    if goal:
        data["version"] = goal["version"]
    headers = {"Origin": BASE, "Idempotency-Key": key or uuid4().hex}
    return (client.patch(URL + "/" + goal["id"], headers=headers, json=data) if goal
            else client.post(URL, headers=headers, json=data))


def goals(client):
    """读取后端重新查询的目标及实际数据库版本。"""
    return client.get(URL).json()["goals"]


def test_multiple_events_and_retry(client):
    """兼项和多轮使用一个目标，重复提交复用结果，退出主项后更新档案推荐。"""
    assert not goals(client)
    rows = [entry(stage="heat"), entry(1500, "2030-04-12", "final", target_time_ms=245120),
            entry(800, "2030-04-13", "final", status="pending_qualification")]
    assert save(client, rows).status_code == 422
    first = save(client, rows, primary=800, key="same")
    assert first.is_success and first.json() == save(client, rows, primary=800, key="same").json()
    assert save(client, rows, primary=1500, key="same").status_code == 409
    goal, = goals(client)
    assert goal["version"] == first.json()["version"]
    assert goal["entries"][1]["target_time_ms"] == 245120
    assert client.get("/api/v1/profile").json()["events"] == [800, 1500]
    entries = goal["entries"]
    entries[-1]["status"] = "scheduled"
    assert save(client, entries, goal, 800).is_success
    goal, = goals(client)
    for r in entries:
        if r["event_m"] == 800:
            r["status"] = "withdrawn"
    assert save(client, entries, goal, 800).status_code == 422
    assert save(client, entries, goal).is_success
    goal, = goals(client)
    assert goal["primary_event_m"] == 1500
    assert client.get("/api/v1/profile").json()["events"] == [1500]
    entries[1]["status"] = "withdrawn"
    assert save(client, entries, goal).is_success
    cancelled, = goals(client)
    assert cancelled["next_date"] is None
    entries[1]["status"] = "scheduled"
    assert save(client, entries, cancelled).is_success


def test_order_dates_conflicts_and_ownership(client):
    """同日时间和先后顺序一致，可交换原位置，跨目标核对日期重叠与编号归属。"""
    assert save(client, [entry(), entry(1500)], primary=800).is_success
    goal, = goals(client)
    a, b = goal["entries"]
    b["local_start_time"], a["local_start_time"] = "09:00", "14:00"
    assert save(client, [a, b], goal, 800).status_code == 422
    assert save(client, [b, a], goal, 800).is_success
    goal, = goals(client)
    assert [r["id"] for r in goal["entries"]] == [b["id"], a["id"]]
    assert save(client, [entry(5000, local_start_time="14:00")]).status_code == 422
    assert save(client, [entry(5000)]).is_success
    first, second = goals(client)
    assert first["overlap"] and second["overlap"]
    assert save(client, first["entries"], second, first["primary_event_m"]).status_code == 422
    assert save(client, [a], goal).status_code == 422
    a["local_date"] = "2030-04-15"
    assert save(client, [b, a], goal, 800).is_success
    changed = next(g for g in goals(client) if g["id"] == goal["id"])
    assert [r["seq_in_day"] for r in changed["entries"]] == [1, 1]


def test_invalid_input_and_history(client):
    """拒绝未知项目、无效日期、重复轮次、未来完赛及覆盖已完成的历史。"""
    for invalid in ([], [entry(day="0001-01-01", status="completed")], [entry(400)], [entry(day="2030-02-29")], [entry(day="2030-04-09")],
                    [entry(local_start_time="24:00")], [entry(target_time_ms=0)], [entry(target_time_ms=True)],
                    [entry(), entry()], [entry(stage="final"), entry(stage="heat")],
                    [entry(stage="heat", status="pending_qualification")], [entry(status="withdrawn")],
                    [entry(status="completed")], [entry(day="2030-04-10", status="completed", local_start_time="08:01")]):
        assert save(client, invalid).status_code == 422
    assert client.post(URL, json={}).status_code == 403
    assert client.post(URL, headers={"Origin": BASE}, json={}).status_code == 422
    assert not goals(client)
    assert save(client, [entry(day="2030-04-10", local_start_time="07:00")]).is_success
    goal, = goals(client)
    row = dict(goal["entries"][0], status="completed")
    assert save(client, [row], goal).is_success
    goal, = goals(client)
    assert save(client, [dict(row, status="withdrawn")], goal).status_code == 422
    assert save(client, [dict(row, target_time_ms=110000)], goal).status_code == 422


def test_concurrency_and_rollback(client, mysql_config, monkeypatch):
    """相同旧版本只允许一次编辑成功。回执失败后所有比赛及触发器的版本变化一起回滚。"""
    assert save(client, [entry()]).is_success
    goal, = goals(client)

    def submit(ms):
        """模拟两个窗口同时修改同一个目标。"""
        return save(client, [dict(goal["entries"][0], target_time_ms=ms)], goal).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(submit, [124000, 125000])) == [200, 409]
    before, = goals(client)

    def fail(*args):
        """模拟最后一步写操作回执失败。"""
        raise pymysql.OperationalError()

    monkeypatch.setattr(race_goals, "_record_operation", fail)
    assert save(client, [*before["entries"], entry(1500)], before, 1500).status_code == 503
    assert goals(client) == [before]
    with connect(mysql_config) as db:
        assert db.execute("SELECT COUNT(*) FROM race_entry").fetchone() == (1,)
        assert db.execute("SELECT COUNT(*) FROM operation").fetchone() == (2,)


def test_concurrent_creation_and_day_swap(client):
    """同一请求并发提交仅建一份。交换两天的比赛，保持原编号且触发器提升版本。"""
    rows = [entry(), entry(1500, day="2030-04-12")]

    def create(_):
        """模拟请求超时，两个相同的创建请求先后到达。"""
        return save(client, rows, primary=800, key="create-again").json()

    with ThreadPoolExecutor(2) as pool:
        left, right = pool.map(create, range(2))
    goal, = goals(client)
    assert left == right and left["id"] == goal["id"]
    first, second = goal["entries"]
    first["local_date"], second["local_date"] = second["local_date"], first["local_date"]
    assert save(client, [first, second], goal, 1500).is_success
    swapped, = goals(client)
    assert swapped["version"] > goal["version"]
    assert [r["id"] for r in swapped["entries"]] == [second["id"], first["id"]]
    assert save(client, swapped["entries"], swapped, 1500).json()["version"] == swapped["version"]


def test_future_edit_preserves_completed_race(client):
    """完成预赛后仍可改决赛日期，目标成绩不会变成实测或额外训练。"""
    heat = entry(day="2030-04-09", stage="heat", status="completed")
    final = entry(stage="final", status="pending_qualification", target_time_ms=110000)
    assert save(client, [heat, final]).is_success
    goal, = goals(client)
    first, last = goal["entries"]
    assert save(client, [first, dict(last, status="scheduled", local_date="2030-04-12")], goal).is_success
    changed, = goals(client)
    assert changed["entries"][0] == first
    assert changed["next_date"] == "2030-04-12"
    assert not client.get("/api/v1/profile").json()["data"]["references"]
    assert client.get("/api/v1/dashboard").json()["session_count"] == 0


def test_outline_consent_and_response(client, monkeypatch):
    """验证同源授权、异常后的解锁以及页面只收到允许展示的字段。"""
    from racecoach.api import race_goals as api
    from unittest.mock import Mock

    url = URL + "/outline?focus=g"
    headers = {"Origin": BASE}
    assert client.post(url, headers=headers).status_code == 403
    url += "&consent=true"
    assert client.post(url).status_code == 403
    model = Mock(spec=api.DeepSeekChatModel)
    monkeypatch.setattr(api, "configured_chat_model", Mock(return_value=model))
    result = dict(model="test", outline={}, readiness=[], sources=[], recent_training={"gaps": []}, weeks=[1])
    run = Mock(side_effect=[ValueError("请先补充比赛目标"), result])
    monkeypatch.setattr(api, "preview", run)
    assert client.post(url, headers=headers).status_code == 422
    response = client.post(url, headers=headers)
    assert response.status_code == 200 and "weeks" not in response.json()


def test_schedule_preview(client, monkeypatch):
    """网页只调用完整排课一次，进度按编号隔离，未通过复核不返回训练内容。"""
    from racecoach.api import race_goals as api
    from unittest.mock import Mock

    token = uuid4()
    url = f"{URL}/schedule?focus=g&token={token}"
    headers = {"Origin": BASE}
    assert client.post(url, headers=headers).status_code == 403
    url += "&consent=true"
    assert client.post(url).status_code == 403
    model = Mock(spec=api.DeepSeekChatModel)
    monkeypatch.setattr(api, "configured_chat_model", lambda: model)
    result = dict(model="test", outline=dict(status="draft", phases=[dict(start="2030-04-11", end="2030-04-11")]),
                  sources=[], weekly_load=dict(status="draft", weeks=[dict(week=1)], sources=[]),
                  schedule=dict(status="draft", review_status="unresolved", checks=[dict(week=1)], sources=[],
                                sessions=[dict(week=1, kind="rest", date="2030-04-11", private="hidden")]),
                  review=dict(status="unresolved", reason="缺少依据", issues=[]), task={"private": True})

    def generate(path, service, *, focus, daily, progress):
        """在生成期间确认只有同一标识可读进度，同时提交不会重复执行。"""
        assert daily and focus == "g" and service is model
        progress(5, "daily_plan", 3)
        path = URL + "/schedule/progress/"
        assert client.get(path + str(token)).json() == {"week": 3, "stage": "daily_plan"}
        assert client.get(path + str(uuid4())).json() == {}
        assert client.post(url, headers=headers).status_code == 409
        return result

    monkeypatch.setattr(api, "preview", generate)
    draft = client.post(url, headers=headers).json()
    assert draft["status"] == "needs_review" and draft["gaps"] == ["缺少依据"]
    assert draft["weeks_count"] == 1 and "task" not in draft
    assert draft["sessions"] == [dict(week=1, kind="rest", date="2030-04-11", blocks=[])]
    assert client.get(f"{URL}/schedule/progress/{token}").json() == {}
    result["review"]["status"] = result["schedule"]["review_status"] = "pass"
    result["review"]["issues"] = [dict(level="warning", fact="注意恢复")]
    response = client.post(url, headers=headers)
    assert response.json()["sessions"] == [dict(week=1, kind="rest", date="2030-04-11", blocks=[])]
    assert response.json()["notices"] == ["注意恢复"]
    # 页面需要按段显示来源和跑休比，原例、推导过程和内部字段仍不对外返回。
    block = dict(type="running", source_id="B1-D1", support_ids=["B1-D2"],
                 between_reps=dict(mode="stand", work_rest_ratio=[1, 1]))
    result["schedule"]["sessions"][0].update(kind="training", blocks=[dict(block, private="hidden")])
    assert client.post(url, headers=headers).json()["sessions"][0]["blocks"] == [block]
    result["review"]["issues"][0]["level"] = "error"
    result["schedule"]["sessions"][0]["id"] = "S1"
    result["review"]["issues"][0].update(target_ids=["S1.B1"], reason="相邻训练间隔需核对")
    flagged = client.post(url, headers=headers).json()
    assert flagged["status"] == "needs_review" and not flagged["resumable"]
    assert any("2030-04-11 第 1 段" in gap and "相邻训练" in gap for gap in flagged["gaps"])
    assert flagged["sessions"][0]["blocks"] == [block]
    result["schedule"].update(status="insufficient", gaps=["第2周缺课"], completed_sessions=[dict(week=1)])
    incomplete = client.post(url, headers=headers).json()
    assert incomplete == dict(status="incomplete", stage="daily_plan", completed_weeks=1, gaps=["第2周缺课"])
    assert "task" not in response.json() and response.headers["cache-control"] == "no-store"



def test_plan_resume_transaction(client, mysql_config, monkeypatch):
    """真实 MySQL 中断后复用回复，模拟明细写入失败，验证整份回滚及重启后取回。"""
    from racecoach.storage import plan_inputs
    from racecoach.storage.plan_runs import plan_run, saved_plan
    from racecoach.adapters.chat_model import ChatModelError

    monkeypatch.setattr(plan_inputs, "now_utc", race_goals.now_utc)
    assert client.put("/api/v1/profile", json=dict(base_revision_id=0,
        personal=dict(sex="female", birth_year=1998), training=dict(experience_months=48, status="regular"),
        preferences=dict(allow_double=True, venues=["track"])),
        headers={"Origin": BASE, "Idempotency-Key": uuid4().hex}).is_success
    assert save(client, [entry()], primary=800).is_success
    focus = goals(client)[0]["id"]
    source = plan_inputs.read_plan_inputs(mysql_config, focus=focus)
    args = (mysql_config, source, focus, "test", 600)
    url = URL + "/schedule/saved?focus=" + focus
    assert client.get(url).json()["status"] == "none"
    request = dict(stage="daily_plan", week=1)
    with pytest.raises(ChatModelError):
        with plan_run(*args) as run:
            first = run.id
            key, hit = run.lookup("排课", request)
            assert hit is None
            run.record(key, {"value": "第一周"})
            run.completed(1)
            with pytest.raises(ValueError, match="重复提交"):
                with plan_run(*args):
                    pytest.fail("不应并发领取任务")
            raise ChatModelError("超时")
    assert client.get(url).json() == dict(status="paused", completed_weeks=1)
    row = dict(id="S1", date="2030-04-10", week=1, start="14:00", kind="training", duration_s=1800, blocks=[])
    other = dict(row, start="17:00")
    race = dict(id="S3", week=1, kind="race", date="2030-04-11")
    result = dict(model="test", task=source["task"], sources=[],
                  outline=dict(status="draft", phases=[dict(start=row["date"], end=race["date"])]),
                  weekly_load=dict(status="draft", weeks=[dict(week=1)], sources=[]),
                  schedule=dict(status="draft", sessions=[row, other, race], review_status="pass",
                                checks=[dict(week=1)], sources=[]),
                  review=dict(status="pass", issues=[]))
    with pytest.raises(pymysql.IntegrityError):
        with plan_run(*args) as run:
            assert run.id == first and run.lookup("排课", request)[1] == {"value": "第一周"}
            assert run.lookup("新指令", request)[1] is None
            run.finish(result)  # 重复课次编号触发数据库主键约束。
    with connect(mysql_config) as db:
        for table in ("plan_revision", "planned_session", "plan_revision_goal"):
            assert not db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    other["id"] = "S2"
    with plan_run(*args) as run:
        assert run.id == first
        revision = run.finish(result)
    with connect(mysql_config) as db:
        assert [tuple(r) for r in db.execute("SELECT seq_in_day,duration_ms FROM planned_session ORDER BY seq_in_day")] == [
            (1, 1800000), (2, 1800000)]
        assert db.execute("SELECT revision_id FROM plan_revision_goal").fetchone()[0] == revision
        assert db.execute("SELECT active_plan_revision_id FROM profile WHERE id=1").fetchone()[0] is None
        assert tuple(db.execute("SELECT state,checkpoint_json FROM job WHERE id=%s", (first,)).fetchone()) == ("succeeded", None)
    assert client.get(url).json()["status"] == "pass"
    assert len(saved_plan(mysql_config, focus)["schedule"]["sessions"]) == 3
    with connect(mysql_config) as db:
        db.execute("UPDATE profile SET version=version+1 WHERE id=1")
    assert client.get(url).json()["status"] == "none"
