"""用隔离 MySQL 和模拟模型验证选课、单课分析、引用复核和权限。"""

from datetime import date
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from racecoach.adapters.chat_model import ChatModelError
from racecoach.api.app import create_app
from racecoach.application import coach_chat
from racecoach.storage.database import connect
from racecoach.storage.coros import save_connection
from racecoach.storage.coros_sync import SyncStorage
from racecoach.storage.knowledge import import_knowledge
from racecoach.storage.session_analysis import candidates
from racecoach.storage.knowledge_search import checked_knowledge, search_knowledge

BASE = "http://127.0.0.1:8765"
DAY = "2025-04-03"
QUESTION = "分析 2025 年 4 月 3 日的力量训练"


def _headers(key=None):
    """默认独立提交，可传入相同编号模拟网络重试。"""
    return {"Origin": BASE, "Idempotency-Key": key or uuid4().hex}


def _manual(client, activity_id, version=None):
    """用实际补录接口创建或更新一堂三组、每组八次的训练。"""
    body = {"version": version, "basics": {"day": DAY, "kind": "strength"},
            "draft": {"minutes": "30", "rpe": "6", "entries": [{"kind": "strength", "values": {
                "exercise": "bench_press", "sets": "3", "amount": "8"}}]}}
    result = client.put(f"/api/v1/training/manual/{activity_id}", headers=_headers(), json=body)
    assert result.status_code == 200, result.text


def _source(path, name, text, events=(), model=True):
    """登记只有分析权限的资料，验证复核阶段没有误用普通问答权限。"""
    import_knowledge(path, {"source_key": name, "title": name, "metadata": {
        "schema_version": 1, "allow_display": True, "allow_model": model, "purposes": ["diagnosis", "plan"]},
        "chunks": [{"locator": "第 1 页", "content": text, "applicable_events": list(events)}]})


class Model:
    """模拟三个独立请求，检查未选中记录、虚构事实和被否决的解释不会传到下一步。"""

    name = "测试模型"

    def __init__(self, fail_review=False):
        """可在复核时触发模型错误。"""
        self.calls = []
        self.fail_review = fail_review

    def complete(self, instruction, data, seconds):
        """按本次模型收到的真实片段和事实编号构造回答。"""
        self.calls.append(data)
        if "evidence" not in data:
            assert "facts" not in data and "activity_query" in instruction
            return {"schema_version": 1, "status": "ok", "data": {
                "route": "diagnosis", "safety": "normal",
                "activity_query": {"day": DAY, "kind": "strength", "period": None},
                "knowledge_query": {"queries": ["力量训练"], "events_m": [], "phase": None}}}
        if "claims" in data:
            assert len(data["facts"]) == 1 and len(data["claims"]) == 2
            if self.fail_review:
                raise ChatModelError("复核超时")
            return {"reviews": [{"claim_key": "a", "status": "supported"}, {"claim_key": "b", "status": "partial"}]}
        fact = next(key for key, text in data["facts"].items() if "卧推" in text)
        ref = data["evidence"][0]["evidence_id"]
        return {"schema_version": 1, "status": "ok", "data": {"claims": [
            {"claim_key": "a", "text": "完成了所记录的练习量。", "fact_ids": [fact], "evidence_ids": [ref]},
            {"claim_key": "b", "text": "已提高力量。", "fact_ids": [fact], "evidence_ids": [ref]},
            {"claim_key": "c", "text": "伪造事实。", "fact_ids": ["unknown"], "evidence_ids": [ref]},
        ]}}


def _ask(client, payload, key=None):
    """模拟网页提交后轮询最终结果。"""
    if "previous_job_id" not in payload:
        payload = {**payload, "consent": client.get("/api/v1/chat/settings").json()["consent"]}
    response = client.post("/api/v1/chat", headers=_headers(key), json=payload)
    assert response.status_code == 202, response.text
    job = client.get("/api/v1/jobs/" + response.json()["job_id"]).json()
    assert job["state"] == "succeeded", job
    return job


@pytest.mark.parametrize("step", ["answer", "review"])
def test_analysis_output_recovery(mysql_config, monkeypatch, step):
    """单课分析重试时仍使用同一课的事实和授权原文，只展示复核通过的结论。"""
    model = Model()
    normal = model.complete
    calls = []

    def respond(instruction, data, seconds):
        """在指定步骤首次返回损坏的数据结构，记录是否只重发该步骤。"""
        stage = "review" if "claims" in data else "answer" if "facts" in data else "route"
        calls.append(stage)
        if stage == step and calls.count(stage) == 1:
            return {"schema_version": 1, "status": "ok", "data": {}}
        return normal(instruction, data, seconds)

    monkeypatch.setattr(model, "complete", respond)
    monkeypatch.setattr(coach_chat, "configured_chat_model", lambda: model)
    with TestClient(create_app(mysql_config), base_url=BASE) as client:
        activity = str(uuid4())
        _manual(client, activity)
        _source(mysql_config, "教材", "力量训练可用组数和每组次数记录。")
        offer = _ask(client, {"text": QUESTION})
        job = _ask(client, {"text": QUESTION, "activity_id": activity, "previous_job_id": offer["job_id"],
                            "consent": offer["result"]["consent"]})
    assert len(calls) == 4 and calls.count(step) == 2 and calls.count("route") == 1
    assert "所记录的练习量" in job["result"]["final_report"]["summary"]
    assert "已提高力量" not in str(job["result"])


@pytest.mark.parametrize("mode", ["normal", "timeout", "empty"])
def test_select_and_analyze(mysql_config, monkeypatch, mode):
    """单一候选仍需确认，过期、篡改或重复选择不能读取更多记录。"""
    model = Model(mode == "timeout")
    monkeypatch.setattr(coach_chat, "configured_chat_model", lambda: model)
    with TestClient(create_app(mysql_config), base_url=BASE) as client:
        activity_id = str(uuid4())
        _manual(client, activity_id)
        if mode != "empty":
            _source(mysql_config, "教材", "力量训练可用组数和每组次数记录。")
        offer = _ask(client, {"text": QUESTION})
        assert offer["result"]["choices"][0]["activity_id"] == activity_id
        assert len(model.calls) == 1 and activity_id not in str(model.calls)
        payload = {"text": QUESTION, "previous_job_id": offer["job_id"], "activity_id": activity_id, "consent": offer["result"]["consent"]}
        for invalid in ({**payload, "activity_id": str(uuid4())}, {**payload, "text": "另一问题"}):
            assert client.post("/api/v1/chat", headers=_headers(), json=invalid).status_code == 409
        # 跨会话确认必须回滚，原会话仍可继续选择。
        cid = client.get("/api/v1/conversations").json()["items"][0]["id"]
        other = client.post("/api/v1/conversations", headers=_headers()).json()["id"]
        assert client.post("/api/v1/chat", headers=_headers(), json={**payload, "conversation_id": other}).status_code == 409
        url = f"/api/v1/conversations/{cid}/messages"
        pending = client.get(url).json()["messages"][-1]
        assert pending["resume_question"] == QUESTION and "job" not in pending
        job = _ask(client, payload, "confirm")
        history = client.get(url).json()["messages"]
        assert len(history) == 4 and {m["turn_id"] for m in history} == {offer["job_id"]}
        assert history[2]["content"] != QUESTION and "resume_question" not in history[1]
        assert _ask(client, payload, "confirm") == job
        assert client.post("/api/v1/chat", headers=_headers(), json=payload).status_code == 409
        result = job["result"]
        summary = result["final_report"]["summary"]
        observed = str(result["observations"])
        assert "3 组，每组 8 次，共 24 次" in observed and "主观负荷 180" in observed
        assert "已提高力量" not in summary and "伪造事实" not in summary and activity_id not in str(model.calls)
        if mode == "normal":
            assert "所记录的练习量" in summary and result["citations"][0]["title"] == "教材"
        else:
            assert "所记录的练习量" not in summary and not result["citations"]
        assert len(model.calls) == (1 if mode == "empty" else 3)
        _manual(client, activity_id, 1)
        old = client.get("/api/v1/jobs/" + job["job_id"]).json()
        assert old["result"]["final_report"]["outcome"] == "stale" and "卧推" not in str(old)


def test_candidate_limits(mysql_config, monkeypatch):
    """日期未说只查七天，时段不明的手工课不能当成下午课。"""
    with TestClient(create_app(mysql_config), base_url=BASE) as client:
        for _ in range(6):
            _manual(client, str(uuid4()))
        monkeypatch.setattr(coach_chat, "configured_chat_model", lambda: Model())
        first = _ask(client, {"text": QUESTION})
        assert len(first["result"]["choices"]) == 5 and first["result"]["choice_pages"] == 2
        second = client.get("/api/v1/jobs/" + first["job_id"] + "?choice_page=2").json()["result"]["choices"]
        assert len(second) == 1 and second[0] not in first["result"]["choices"]
        with connect(mysql_config) as db:
            filters = {"day": None, "period": None, "kind": "strength"}
            assert len(candidates(db, filters, date(2025, 4, 9))[1]) == 6
            assert not candidates(db, filters, date(2025, 4, 10))[1]
            assert not candidates(db, {**filters, "period": "afternoon"}, date(2025, 4, 3))[1]


def test_diagnosis_scope(mysql_config):
    """诊断可用未核对资料，通用后备不引入异项或无权外发的片段，排课仍从严。"""
    create_app(mysql_config)
    _source(mysql_config, "通用", "间歇训练有恢复段。")
    _source(mysql_config, "其他", "间歇训练课例。", [5000])
    _source(mysql_config, "未标", "5K 间歇训练。")
    _source(mysql_config, "本地", "间歇训练。", model=False)
    opts = dict(events_m=[800], model_use=True, display_required=True, allow_background=True)
    hits = search_knowledge(mysql_config, ["间歇训练"], purpose="diagnosis", **opts)["data"]["hits"]
    assert [item["title"] for item in hits] == ["通用"]
    with connect(mysql_config) as db:
        assert not checked_knowledge(db, hits, model_use=True)
        assert checked_knowledge(db, hits, model_use=True, purpose="diagnosis") == hits
    _source(mysql_config, "专项", "间歇训练。", [800])
    hits = search_knowledge(mysql_config, ["间歇训练"], purpose="diagnosis", **opts)["data"]["hits"]
    assert [item["title"] for item in hits] == ["专项", "通用"]
    assert not search_knowledge(mysql_config, ["间歇训练"], purpose="plan", **opts)["data"]["hits"]


def test_running_period_laps_and_account(mysql_config):
    """跨九点的相邻记录同属早上。分圈不等于工作趟，切换账号后原选择无效。"""
    from racecoach.domain.session_analysis import session_facts
    from racecoach.storage.session_analysis import selected_row

    create_app(mysql_config)
    save_connection(mysql_config, "test-coros", "dummy", {"fetched_at": "2025-04-03T12:00:00.000Z"})
    with connect(mysql_config) as db:
        db.begin_write()
        for index, (start, end) in enumerate([("00:50", "00:57"), ("01:04", "01:11")]):
            SyncStorage._save_activity(db, "test-coros", {
                "external_id": str(index), "timezone": "Asia/Shanghai", "local_date": DAY,
                "starts_at": f"{DAY}T{start}:00.000Z", "ends_at": f"{DAY}T{end}:00.000Z",
                "distance_m": 400, "duration_ms": 420000, "data": {"schema_version": 1, "kind": "run",
                "sport_name": "场地跑", "coros_training_load": 0, "average_heart_rate_bpm": 148,
                "segments": [{"segment_id": "a", "distance_m": 400, "duration_ms": 80000, "phase": None}]}})
    with connect(mysql_config) as db:
        filters = {"day": DAY, "period": "early", "kind": "run"}
        choices = candidates(db, filters, date(2025, 4, 3))[1]
        assert len(choices) == 2
        snapshot = choices[0]["snapshot"]
        lines = str(session_facts(selected_row(db, snapshot)))
        assert "用途未知" in lines and "3 分 20 秒/公里" in lines and "仅供估算" in lines
        assert "高驰负荷 0" in lines and "平均心率 148" in lines
    save_connection(mysql_config, "other", "dummy", {"fetched_at": "2025-04-03T13:00:00.000Z"})
    with connect(mysql_config) as db:
        assert selected_row(db, snapshot) is None
