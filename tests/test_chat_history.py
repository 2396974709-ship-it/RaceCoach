"""使用隔离 MySQL 和模型替身检查追问、历史权限、提示词及重新选课。"""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from racecoach.api.app import create_app
from racecoach.application import coach_chat
from racecoach.application.chat_context import fit_request
from racecoach.application.chat_history import resolve
from racecoach.storage.knowledge import withdraw_knowledge
from test_coach_chat import BASE, _book, _status
from test_session_analysis import Model, QUESTION, _headers, _manual, _source


class Dialogue:
    """记录实际的模型输入。只模拟分类和文本输出，检索和权限走生产代码。"""

    name = "追问测试"

    def __init__(self):
        """为每个测试隔离请求和改写结果。"""
        self.calls = []
        self.resolved = None
        self.ask = False

    def complete(self, instruction, data, seconds):
        """根据步骤返回可核对的一条结论，澄清模式下停止后续搜索。"""
        self.calls.append((instruction, data))
        if "claims" in data:
            return {"reviews": [{"claim_key": "a", "status": "supported"}]}
        if "evidence" in data:
            return {"schema_version": 1, "status": "ok", "data": {"claims": [
                {"claim_key": "a", "text": "按动作记录组数和次数。", "fact_ids": [],
                 "evidence_ids": [data["evidence"][0]["evidence_id"]]}]}}
        if self.ask:
            return {"schema_version": 1, "status": "needs_input", "data": {
                "safety": "normal", "route": "clarify", "missing_fields": ["training_topic"],
                "clarification_question": "你指的是组数还是次数？"}}
        return {"schema_version": 1, "status": "ok", "data": {
            "safety": "normal", "route": "knowledge", "resolved_question": self.resolved,
            "knowledge_query": {"queries": ["力量训练"], "events_m": [800], "phase": None}}}


def send(client, text, cid=None, **options):
    """按页面实际授权提问并读取已核对的结果。"""
    payload = {"text": text, "conversation_id": cid, **options}
    if not options:
        payload["consent"] = client.get("/api/v1/chat/settings").json()["consent"]
    response = client.post("/api/v1/chat", json=payload, headers=_headers())
    job = _status(client, response)
    assert job["state"] == "succeeded", job
    return response.json()["conversation_id"], job


@pytest.fixture
def dialogue(mysql_config, monkeypatch):
    """在真实接口创建当前模型可用的知识库。"""
    model = Dialogue()
    monkeypatch.setattr(coach_chat, "configured_chat_model", lambda: model)
    with TestClient(create_app(mysql_config), base_url=BASE) as client:
        _book(mysql_config, "练习", model=True)
        yield client, model


def test_follow_up(dialogue):
    """核对任务原话、改写、压缩前完整历史和提示词按需加载。"""
    client, model = dialogue
    cid, job = send(client, "800米力量训练是什么？")
    assert job["result"]["final_report"]["outcome"] == "answered"
    assert "history" not in model.calls[0][1]
    model.resolved = "800米力量训练怎样记录？"
    for index in range(4):
        before = len(model.calls)
        _, job = send(client, "它怎样记录？", cid)
        assert job["result"]["final_report"]["outcome"] == "answered"
        routing, answer, review = model.calls[before:]
        assert "同一对话的追问" in routing[0]
        assert len(routing[1]["history"]) == index + 1
        for _, data in [answer, review]:
            assert "history" not in data
            assert data["todo"]["goal"] == "它怎样记录？"
            assert data["todo"]["resolved_question"] == model.resolved
    _, other = send(client, "怎么提高它？")
    assert "history" not in model.calls[-1][1]
    assert other["result"]["final_report"]["outcome"] == "clarify"


def test_ambiguous_and_local(dialogue):
    """多义时只问一个问题，下一句能看到澄清。仅本机问题不得被下轮补发。"""
    client, model = dialogue
    cid, _ = send(client, "力量训练如何记录？")
    model.ask = True
    _, job = send(client, "这个呢？", cid)
    assert len(model.calls) == 4 and job["result"]["final_report"]["summary"] == "你指的是组数还是次数？"
    model.ask = False
    model.resolved = "力量训练组数怎样记录？"
    send(client, "组数", cid)
    assert model.calls[4][1]["history"][-1]["answer"] == "你指的是组数还是次数？"
    send(client, "不要外发的内容", cid, local_only=True)
    assert len(model.calls) == 7
    send(client, "力量训练", cid)
    assert "history" not in model.calls[7][1] and "不要外发" not in str(model.calls)


@pytest.mark.parametrize("change", ["model", "withdraw"])
def test_history_permissions(dialogue, mysql_config, change):
    """接收方变化、资料撤回后，旧原话和回答都不再进入模型。"""
    client, model = dialogue
    cid, _ = send(client, "800米力量训练")
    if change == "model":
        model.name = "新模型"
    else:
        withdraw_knowledge(mysql_config, "练习")
    send(client, "怎么提高它？", cid)
    assert "history" not in model.calls[3][1]


def test_session_reference(mysql_config, monkeypatch):
    """同日两课只能确认指代的一堂。模型看不到数据库编号和上一堂的训练明细。"""
    model = Model()
    original = model.complete

    def complete(instruction, data, seconds):
        """模拟模型返回当前请求给出的临时课号。"""
        result = original(instruction, data, seconds)
        if "history" in data:
            result["data"].update(session_ref="S1", resolved_question="这堂力量训练记录了几组？")
        return result

    model.complete = complete
    monkeypatch.setattr(coach_chat, "configured_chat_model", lambda: model)
    with TestClient(create_app(mysql_config), base_url=BASE) as client:
        aid = str(uuid4())
        _manual(client, aid)
        _manual(client, str(uuid4()))
        _source(mysql_config, "教材", "力量训练可用组数和每组次数记录。")
        cid, offer = send(client, QUESTION)
        send(client, QUESTION, cid, previous_job_id=offer["job_id"], activity_id=aid, consent=offer["result"]["consent"])
        _, follow = send(client, "这堂课几组？", cid)
        assert [c["activity_id"] for c in follow["result"]["choices"]] == [aid]
        history = model.calls[-1]["history"]
        assert history[0]["session_ref"] == "S1" and aid not in str(history) and "卧推" not in str(history)
        _, answer = send(client, "这堂课几组？", cid, previous_job_id=follow["job_id"], activity_id=aid,
                         consent=follow["result"]["consent"])
        assert "observations" in answer["result"]


def test_constraints_and_budget():
    """冲突时回退到原话或追问。预算紧张时先删最早整轮。"""
    history = [{"question": "800米力量训练"}]
    for question in ["5000米赛前怎么练", "跑了6个800米", "不要力量训练"]:
        result = resolve(question, {"resolved_question": "800米力量训练"}, history, ["力量"], [800], None)
        assert result[0] == question and not result[1]
    assert resolve("那5000米赛前呢", {"resolved_question": "800米赛后训练"}, history, ["力量"], [], None) is None
    turns = [{"question": "长" * 1000}, {"question": "短"}]
    payload, _ = fit_request("提示", {"todo": {"goal": "问题"}, "history": turns}, 2600, 200)
    assert payload["history"] == turns[1:]


def test_corrected_goal_and_session_consent():
    """只查更正后的项目和阶段，单课改写不能把未确认的心率带入分析。"""
    history = [{"question": "800米赛前训练"}]
    text = "不是800米，是5000米赛后恢复"
    actual = resolve(text, {"resolved_question": text}, history, ["800米训练", "恢复"], [800], "赛后")
    assert actual == (text, ["恢复"], [5000], "赛后")
    text = "这堂课强度如何？"
    assert resolve(text, {"resolved_question": "这堂训练的心率怎样？", "route": "diagnosis"},
                   history, ["强度"], [], None) is None


def test_withdraw_during_rewrite(dialogue, mysql_config, monkeypatch):
    """识别过程中撤回旧引用，后续不得把据此补全的问题交给回答模型。"""
    client, model = dialogue
    cid, _ = send(client, "800米力量训练")
    original = model.complete
    model.resolved = "800米力量训练怎么记录？"

    def withdraw(instruction, data, seconds):
        """在模型收到获准历史之后模拟资料撤回。"""
        result = original(instruction, data, seconds)
        withdraw_knowledge(mysql_config, "练习")
        return result

    monkeypatch.setattr(model, "complete", withdraw)
    _, job = send(client, "它怎么记录？", cid)
    assert len(model.calls) == 4 and job["result"]["final_report"]["outcome"] == "stale"


def test_phase_count_and_missing_reference():
    """冲突的训练阶段不能污染搜索。改写少一趟时不能把修改后的数量交给回答模型。"""
    history = [{"question": "备战800米"}]
    text = "800米赛前怎么练力量？"
    result = resolve(text, {"resolved_question": text}, history, ["赛后力量", "力量训练"], [800], "赛前")
    assert result[1] == ["力量训练"]
    assert resolve("这堂课6趟150米", {"resolved_question": "这堂课5趟150米的强度如何？"},
                   history, ["强度"], [], None) is None
    assert resolve("怎么提高它？", {"resolved_question": "怎么提高力量？"}, [], ["力量"], [], None) is None


def test_social_reply_preserves_topic(dialogue, monkeypatch):
    """闲聊直接使用模型原话，随后的追问仍能看到训练主题。"""
    client, model = dialogue
    cid, _ = send(client, "800米力量训练是什么？")
    reply = "你好呀，今天想聊聊什么？"

    def social(instruction, data, seconds):
        """只模拟本次识别，不允许额外生成或检索。"""
        assert "data.reply" in instruction and "evidence" not in data
        return {"schema_version": 1, "status": "ok", "data": {
            "route": "smalltalk", "safety": "normal", "reply": reply}}

    with monkeypatch.context() as patch:
        patch.setattr(model, "complete", social)
        _, job = send(client, "你好", cid)
        assert job["result"]["final_report"]["summary"] == reply
    model.resolved = "800米力量训练怎样记录？"
    send(client, "它怎样记录？", cid)
    assert model.calls[3][1]["history"][0]["question"] == "800米力量训练是什么？"


@pytest.mark.parametrize("mode", ["failed", "knowledge_gap"])
def test_no_answer_keeps_previous_context(dialogue, monkeypatch, mode):
    """没有形成可引用答案的任务不参与改写，也不能阻断此前有效轮次。"""
    client, model = dialogue
    cid, _ = send(client, "800米力量训练是什么？")

    def unavailable(instruction, data, seconds):
        """模拟识别失败或本机查询不到内容。"""
        if mode == "failed":
            raise coach_chat.ChatModelError("测试中断")
        return {"schema_version": 1, "status": "ok", "data": {
            "route": "knowledge", "safety": "normal",
            "knowledge_query": {"queries": ["无匹配资料"], "events_m": [], "phase": None}}}

    with monkeypatch.context() as patch:
        patch.setattr(model, "complete", unavailable)
        response = client.post("/api/v1/chat", headers=_headers(), json={
            "text": "无匹配资料", "conversation_id": cid,
            "consent": client.get("/api/v1/chat/settings").json()["consent"]})
        assert _status(client, response)["result"]["final_report"]["outcome"] == mode
    model.resolved = "800米力量训练怎样记录？"
    send(client, "它怎样记录？", cid)
    assert [turn["question"] for turn in model.calls[3][1]["history"]] == ["800米力量训练是什么？"]
