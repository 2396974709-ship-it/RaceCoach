"""第一阶段回归样本。只用虚构训练、隔离 MySQL 和可检查的模型替身。"""

import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from racecoach.api.app import create_app
from racecoach.application import coach_chat as chat
from racecoach.domain.knowledge import target_events
from racecoach.domain.session_analysis import session_facts
from test_session_analysis import BASE, QUESTION, Model, _headers, _manual, _source


@pytest.mark.parametrize("question,expected", [
    ("备战5000米，昨天跑了6×800米", [5000]),
    ("备战5000米，昨天跑了6个800米", [5000]),
    ("备战5000米，每趟800米", [5000]),
    ("跑了6个800米", []),
    ("备战5K，做六趟 800 米，按1500米配速", [5000]),
    ("800、1500米兼项", [800, 1500]),
    ("备战800米间歇训练", [800]),
    ("800米备赛用5K配速", [800]),
    ("5K配速", [5000]),
    ("昨天跑了800米×6", []),
])
def test_a01_events(question, expected):
    """比赛项目须完全一致，组次和配速参照不能扩大项目范围。"""
    assert target_events(question) == expected


def _row(data, source="manual"):
    """构造与单课查询相同的必要列，时间和负荷缺失时保留空值。"""
    return dict(activity_id="sample", version=1, source=source, data_json=json.dumps(data),
                local_date="2025-04-03", starts_at=None, duration_ms=None, distance_m=None,
                supplement_version=None, supplement_json=None, needs_review=0)


def test_a03_strength():
    """同一动作既保留汇总，也保留各自的重量、组次和目标。"""
    row = _row({"kind": "strength", "strength_goal": "power", "strength_sets": [
        dict(exercise_key="bench_press", set_count=3, reps_per_set=8, added_weight_g=20500),
        dict(exercise_key="bench_press", set_count=2, reps_per_set=4, percent_1rm=80)]})
    lines = list(session_facts(row).values())
    assert "爆发力" in str(lines)
    assert any("3 组" in s and "每组 8 次" in s and "20.5 公斤" in s for s in lines)
    assert any("2 组" in s and "每组 4 次" in s and "80%" in s for s in lines)
    assert "共 32 次" in str(lines)


def test_a03_tail():
    """明细有限时保留指定圈和末圈，原始分圈不能擅自解释为最后一趟。"""
    row = _row({"kind": "run", "average_heart_rate_bpm": 148, "segments": [
        dict(segment_id=str(n), distance_m=400, duration_ms=80000, phase=None) for n in range(80)]}, "coros")
    lines = list(session_facts(row, "第53圈和最后一圈如何").values())
    assert "第 53 圈" in str(lines) and "第 80 圈" in str(lines)
    assert "心率" not in str(lines) and "80 条" in str(lines)
    assert sum("高驰第" in s for s in lines) <= 40
    assert "平均心率" in str(session_facts(row, "心率怎样"))


def _draft(*texts):
    """给每个文本相同的编号，方便模拟模型重复使用编号。"""
    return {"schema_version": 1, "status": "ok", "data": {"claims": [
        dict(claim_key="a", text=text, fact_ids=["F1"], evidence_ids=["K"]) for text in texts]}}


def test_a06_duplicate():
    """编号冲突时不能随意选第一条。"""
    assert chat._draft_claims(_draft("支持", "反对"), {"K": {}}, {"F1": "卧推"}) == ([], True)


@pytest.mark.parametrize("text", ["共 999 次", "共九十九次", "共３２次", "用时40s", "{fact:F2}"])
def test_a06_invented(text):
    """即使事实编号合法，也不能手写训练数字或偷换引用。"""
    assert chat._draft_claims(_draft(text), {"K": {}}, {"F1": "共 24 次"}) == ([], True)


def test_a06_render():
    """复核和最终展示看到相同的后端事实。"""
    claims, incomplete = chat._draft_claims(_draft("记录为{fact:F1}。"), {"K": {}}, {"F1": "共 24 次"})
    assert not incomplete and claims[0]["text"] == "记录为共 24 次。"


class Probe(Model):
    """仅模拟分流和模型回答，选课、检索、复核及发布均运行生产代码。"""

    url = "http://127.0.0.1:1234/v1/chat/completions"
    safety = "normal"

    def complete(self, instruction, data, seconds):
        """模拟泛化检索词，并允许在测试中指定本轮安全结果。"""
        reply = super().complete(instruction, data, seconds)
        if "evidence" not in data:
            reply["data"]["knowledge_query"]["queries"] = ["训练负荷"]
            reply["data"]["safety"] = self.safety
        return reply


@pytest.fixture
def scenario(mysql_config, monkeypatch):
    """每个流程独立使用一堂卧推课，只导入动作依据。"""
    model = Probe()
    monkeypatch.setattr(chat, "configured_chat_model", lambda: model)
    with TestClient(create_app(mysql_config), base_url=BASE) as client:
        _manual(client, str(uuid4()))
        _source(mysql_config, "动作", "卧推可以按组次记录。")
        yield client, model


def _post(client, **extra):
    """按界面显示的授权提交。旧版本没有设置接口时按原契约复现。"""
    settings = client.get("/api/v1/chat/settings")
    payload = {"text": QUESTION, **extra}
    if settings.is_success and "previous_job_id" not in extra:
        payload["consent"] = settings.json()["consent"]
    return client.post("/api/v1/chat", headers=_headers(), json=payload)


def _job(client, **extra):
    """测试客户端会等待后台任务完成，因此只需查一次。"""
    response = _post(client, **extra)
    assert response.status_code == 202, response.text
    return client.get("/api/v1/jobs/" + response.json()["job_id"]).json()


def _choice(client):
    """把选中活动、原问题和本次确认一起交回，兼容修复前的旧页面。"""
    job = _job(client)
    result = job["result"]
    payload = dict(previous_job_id=job["job_id"], activity_id=result["choices"][0]["activity_id"])
    if "consent" in result:
        payload.update(consent=result["consent"])
    return payload


def test_a02_search(scenario):
    """笼统提问时，选课后要能从实际动作找到依据。"""
    client, model = scenario
    choice = _choice(client)
    assert len(model.calls) == 1 and "卧推" not in str(model.calls)
    result = _job(client, **choice)["result"]
    assert result["citations"] and "卧推" in str(model.calls[1]["facts"])


def test_a04_pause(scenario):
    """明确暂停必须落库，解除须核对版本，重复点击不再次改状态。"""
    client, model = scenario
    model.safety = "pause"
    assert _job(client)["result"]["final_report"]["outcome"] == "paused"
    state = client.get("/api/v1/chat/settings").json()
    assert state["safety_state"] == "paused"
    headers = _headers()
    for _ in range(2):
        response = client.post("/api/v1/safety/resume", headers=headers, json={"epoch": state["epoch"]})
        assert response.json()["epoch"] == state["epoch"] + 1
    assert client.post("/api/v1/safety/pause", headers=_headers(), json={"epoch": state["epoch"]}).status_code == 409


def test_a04_clarify(scenario):
    """过去的情况可接回原问题，不能重复使用已回答的追问。"""
    client, model = scenario
    model.safety = "clarify"
    job = _job(client)
    assert job["result"]["final_report"]["outcome"] == "needs_input"
    payload = dict(previous_job_id=job["job_id"], safety_answer="past", consent=job["result"]["consent"])
    model.safety = "normal"
    assert _job(client, **payload)["result"]["choices"]
    assert model.calls[-1]["todo"]["safety_answer"] == "past"
    assert _post(client, **payload).status_code == 409


def test_a04_epoch(scenario):
    """暂停再解除也不能恢复之前的选课权限。"""
    client, model = scenario
    choice = _choice(client)
    epoch = client.get("/api/v1/chat/settings").json()["epoch"]
    for action in ("pause", "resume"):
        epoch = client.post("/api/v1/safety/" + action, headers=_headers(), json={"epoch": epoch}).json()["epoch"]
    assert _post(client, **choice).status_code == 409 and len(model.calls) == 1


def test_a05_no_consent(scenario):
    """首次发送原话也需要确认服务。"""
    client, model = scenario
    response = client.post("/api/v1/chat", headers=_headers(), json={"text": QUESTION})
    assert response.status_code == 409 and not model.calls


def test_a05_recipient(scenario):
    """同名模型换地址后，不能收到用户选中的指标。"""
    client, model = scenario
    choice = _choice(client)
    model.url = "http://127.0.0.1:4321/v1/chat/completions"
    assert _post(client, **choice).status_code == 409 and len(model.calls) == 1
