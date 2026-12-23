"""验收问答接口、资料权限、复核前的页面数据，以及任务重试和回滚。"""

import json
from concurrent.futures import ThreadPoolExecutor
from pymysql import Error as DatabaseError
from threading import Event
from uuid import uuid4

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient

from racecoach.adapters import chat_model
from racecoach.adapters.chat_model import ChatModelError, DeepSeekChatModel, LocalChatModel
from racecoach.api.app import create_app
from racecoach.storage.chat_jobs import ChatJobs
from racecoach.storage.database import connect
from racecoach.storage.knowledge import import_knowledge, withdraw_knowledge

BASE = "http://127.0.0.1:8765"
QUESTION = "800 米的力量训练是什么？"


@pytest.fixture
def chat_app(tmp_path, mysql_config, monkeypatch):
    """每个用例使用临时数据库，默认关闭模型配置。"""
    monkeypatch.delenv("RACECOACH_CHAT_MODEL_URL", raising=False)
    monkeypatch.delenv("RACECOACH_CHAT_MODEL_NAME", raising=False)
    monkeypatch.setattr(chat_model, "DEEPSEEK_ENV_PATH", tmp_path / ".env")
    path = mysql_config
    return create_app(path), path


def _book(path, name, *, model=False, display=True, status="verified", events=(800,), extra=""):
    """按实际导入流程登记一段带项目、定位和权限的测试资料。"""
    import_knowledge(path, {"source_key": name, "title": name,
                           "metadata": {"schema_version": 1, "allow_display": display,
                                        "allow_model": model, "purposes": ["knowledge"]},
                           "chunks": [{"locator": "第 7 页", "heading": "力量训练",
                                       "content": "力量训练可记录动作、组数和每组次数。" + extra,
                                       "applicable_events": list(events), "evidence_status": status}]})


def _submit(client, question=QUESTION, *, key=None, origin=BASE):
    """按浏览器契约提交一条问题，可沿用提交编号模拟重发。"""
    consent = client.get("/api/v1/chat/settings").json()["consent"]
    return client.post("/api/v1/chat", json={"text": question, "consent": consent},
                       headers={"Origin": origin, "Idempotency-Key": key or uuid4().hex})


def _status(client, response):
    """使用提交返回的编号读取问答任务。"""
    assert response.status_code == 202
    return client.get(f"/api/v1/jobs/{response.json()['job_id']}").json()


def test_local_search_retries_and_withdrawal(chat_app):
    """允许展示的原文都能展开，撤回后旧回答也隐藏。"""
    app, path = chat_app
    _book(path, "已核对")
    _book(path, "查阅线索", status="lead", extra="扫描误字")
    _book(path, "不同项目", events=(1500,))
    _book(path, "不可展示", display=False, model=True)
    with TestClient(app, base_url=BASE) as client:
        first = _submit(client, key="same-submit")
        assert _submit(client, key="same-submit").json() == first.json()
        assert _submit(client, "换了内容", key="same-submit").status_code == 409
        job = _status(client, first)
        assert job["state"] == "succeeded"
        assert job["result"]["final_report"]["outcome"] == "sources"
        assert "model_notice" not in job["result"]
        assert "_evidence" not in job["result"]
        sources = {hit["title"]: hit for hit in job["result"]["citations"]}
        assert set(sources) == {"已核对", "查阅线索"}
        assert sources["查阅线索"]["excerpt"].endswith("扫描误字")
        assert sources["已核对"]["excerpt"].startswith("力量训练")
        withdraw_knowledge(path, "已核对")
        assert "已更新或撤回" in _status(client, first)["result"]["final_report"]["summary"]
    with connect(path) as db:
        assert db.execute("SELECT input_json,checkpoint_json FROM job").fetchall() == [("{}", None)]


def test_validates_requests_and_handles_empty_knowledge(chat_app):
    """拒绝越权、空白、超长和格式不符请求，无命中时提供可读结果。"""
    app, _ = chat_app
    with TestClient(app, base_url=BASE) as client:
        assert _submit(client, origin="https://other.example").status_code == 403
        assert _submit(client, " \n ").status_code == 422
        assert _submit(client, "问" * 4001).status_code == 422
        assert client.post("/api/v1/chat", headers={"Origin": BASE}, json={"text": "查询"}).status_code == 422
        headers = {"Origin": BASE, "Idempotency-Key": "format"}
        assert client.post("/api/v1/chat", headers=headers, content="{}").status_code == 415
        assert client.post("/api/v1/chat", headers={**headers, "Content-Type": "application/json"},
                           content=b"?" * 50_001).status_code == 413
        sent = _submit(client, "不存在的测试术语")
        job = _status(client, sent)
        assert job["result"]["final_report"]["outcome"] == "knowledge_gap"
        assert job["result"]["citations"] == []
        assert client.get(f"/api/v1/jobs/{job['job_id']}", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403


def _routing():
    """模拟模型分流和关键词改写。"""
    return {"schema_version": 1, "status": "ok", "data": {"route": "knowledge", "safety": "normal",
            "knowledge_query": {"queries": ["力量训练"], "events_m": [1500]}}}


class _FakeModel:
    """模拟分流、草稿和复核，可停在复核中检查接口有无泄露草稿。"""

    name = "测试模型 v1"

    def __init__(self, *, background=False):
        """记录调用并控制测试是否同时提供通用背景。"""
        self.background = background
        self.calls = []
        self.reviewing, self.release = Event(), Event()

    def complete(self, instruction, data, seconds):
        """构造一条受支持、一条不受支持和一条引用错编号的结论。"""
        self.calls.append(list(data))
        assert list(data)[0] == "todo"
        assert seconds > 0
        if "evidence" not in data:
            return _routing()
        # 生成同时看到专项与通用原理，复核仅重发实际引用的专项证据。
        expected = ["双重授权"] if "claims" in data or not self.background else ["双重授权", "未标项目"]
        assert [item["title"] for item in data["evidence"]] == expected
        assert data["todo"]["events_m"] == [800]
        assert data["evidence"][0]["heading"] == "力量训练"
        ref = data["evidence"][0]["evidence_id"]
        if "claims" not in data:
            return {"schema_version": 1, "status": "ok", "data": {"claims": [
                {"claim_key": "good", "text": "可以按动作记录组数和每组次数。", "fact_ids": [], "evidence_ids": [ref]},
                {"claim_key": "bad", "text": "无依据的草稿", "fact_ids": [], "evidence_ids": [ref]},
                {"claim_key": "fake", "text": "假出处", "fact_ids": [], "evidence_ids": ["from-other-job"]},
            ]}}
        assert [claim["claim_key"] for claim in data["claims"]] == ["good", "bad"]
        self.reviewing.set()
        assert self.release.wait(5)
        return {"reviews": [{"claim_key": "good", "status": "supported"},
                            {"claim_key": "bad", "status": "unsupported"}]}


@pytest.mark.parametrize("stage", ["answering", "verifying", "always", "withdraw"])
def test_invalid_output_retries_only_current_step(chat_app, monkeypatch, stage):
    """损坏的回答或复核最多重试一次，撤权后不能重发，失败时不泄露草稿。"""
    app, path = chat_app
    model = _FakeModel()
    model.release.set()
    normal = model.complete
    calls = []

    def respond(instruction, data, seconds):
        """模拟模型返回截断正文或缺失结论列表，其他步骤沿用正常测试响应。"""
        step = "verifying" if "claims" in data else "answering" if "evidence" in data else "routing"
        calls.append(step)
        if step == "answering" and stage == "withdraw":
            withdraw_knowledge(path, "双重授权")
            return {}
        if step == "answering" and stage == "always":
            return {"schema_version": 1, "status": "ok", "data": {"raw": "未核实草稿"}}
        if step == stage and calls.count(step) == 1:
            raise chat_model.InvalidModelOutput("截断", "truncated")
        return normal(instruction, data, seconds)

    monkeypatch.setattr(model, "complete", respond)
    monkeypatch.setattr(LocalChatModel, "from_environment", lambda: model)
    _book(path, "双重授权", model=True)
    with TestClient(app, base_url=BASE) as client:
        job = _status(client, _submit(client))
    result = job["result"]
    assert "未核实草稿" not in str(result) and "无依据的草稿" not in str(result)
    assert calls.count("routing") == 1
    with connect(path) as db:
        row = db.execute("SELECT result_json FROM job WHERE id=%s", (job["job_id"],)).fetchone()
    audit = json.loads(row[0])["_audit"]
    assert audit["calls"] == len(calls)
    if stage == "withdraw":
        assert len(calls) == 2 and not result.get("citations")
    elif stage == "always":
        assert len(calls) == 3 and result["citations"]
        assert result["final_report"]["outcome"] == "sources"
    else:
        assert len(calls) == 4 and calls.count(stage) == 2
        assert audit["output_errors"] == {stage: ["truncated"]}
        assert "按动作记录" in result["final_report"]["summary"]


@pytest.mark.parametrize("withdraw", [False, True])
def test_model_answer_is_hidden_until_verification(chat_app, monkeypatch, withdraw):
    """独立检查通过才展示回答。复核期间撤回原文时，检查通过也不能发布。"""
    app, path = chat_app
    model = _FakeModel(background=True)
    monkeypatch.setattr(LocalChatModel, "from_environment", lambda: model)
    _book(path, "双重授权", model=True, status="lead")
    _book(path, "仅供展示", extra="内容二")
    _book(path, "仅供模型", model=True, display=False, extra="内容三")
    _book(path, "其他项目", model=True, events=(5000,), extra="内容四")
    _book(path, "未标项目", model=True, events=(), extra="内容五")
    _book(path, "模型误选的项目", model=True, events=(1500,), extra="内容六")
    with TestClient(app, base_url=BASE) as client, ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(_submit, client, key="model-request")
        try:
            assert model.reviewing.wait(5)
            duplicate = _submit(client, key="model-request")
            stage = _status(client, duplicate)
            assert stage["stage"] == "verifying" and stage["state"] == "running" and stage["result"] is None
            if withdraw:
                withdraw_knowledge(path, "双重授权")
        finally:
            model.release.set()
        original = pending.result(timeout=5)
        assert original.json() == duplicate.json()
        result = _status(client, original)["result"]
        assert len(model.calls) == 3
        assert "无依据的草稿" not in str(result) and "假出处" not in str(result)
        if withdraw:
            # 已撤回的专项依据和结论不可见，仍有效的通用原文可以展示。
            assert [c["title"] for c in result["citations"]] == ["未标项目"]
            assert result["final_report"]["outcome"] == "knowledge_gap"
            assert "可以按动作记录" not in result["final_report"]["summary"]
        else:
            assert result["final_report"]["outcome"] == "partial"
            assert result["final_report"]["summary"] == "可以按动作记录组数和每组次数。 [1]"
            assert result["citations"][0]["number"] == 1
            assert result["model_notice"] == "该结果为【测试模型 v1】大模型给出的建议，仅供参考。"


def test_model_refuses_external_url_and_failed_round_can_retry(chat_app, monkeypatch):
    """不接受外部模型地址，失败留出重新提问的路径。"""
    app, _ = chat_app
    monkeypatch.setenv("RACECOACH_CHAT_MODEL_NAME", "testing")
    monkeypatch.setenv("RACECOACH_CHAT_MODEL_URL", "https://example.invalid/v1/chat/completions")
    with pytest.raises(ChatModelError):
        LocalChatModel.from_environment()
    with TestClient(app, base_url=BASE) as client:
        failed = _status(client, _submit(client))
        assert failed["state"] == "failed"
        assert "example" not in str(failed)
        monkeypatch.delenv("RACECOACH_CHAT_MODEL_NAME")
        monkeypatch.delenv("RACECOACH_CHAT_MODEL_URL")
        assert _status(client, _submit(client))["state"] == "succeeded"


def test_rejected_claim_shows_only_current_sources(chat_app, monkeypatch):
    """查到原文但结论未通过时，用户仍可自行查看出处，不能看到被拒的结论。"""
    app, path = chat_app
    _book(path, "双重授权", model=True, status="lead")
    model = _FakeModel()
    original = model.complete

    def reject_claims(instruction, data, seconds):
        """回答步骤沿用测试模型，独立复核不支持任何结论。"""
        if "claims" in data:
            return {"reviews": [{"claim_key": claim["claim_key"], "status": "partial"}
                                for claim in data["claims"]]}
        return original(instruction, data, seconds)

    monkeypatch.setattr(model, "complete", reject_claims)
    monkeypatch.setattr(LocalChatModel, "from_environment", lambda: model)
    with TestClient(app, base_url=BASE) as client:
        sent = _submit(client)
        result = _status(client, sent)["result"]
        assert "没有结论通过" in result["final_report"]["summary"]
        assert "无依据的草稿" not in str(result) and "模型给出的建议" not in str(result)
        assert result["citations"][0]["excerpt"].startswith("力量训练")
        withdraw_knowledge(path, "双重授权")
        assert "citations" not in _status(client, sent)["result"]


@pytest.mark.parametrize("finish", ["stop", "length"])
def test_model_adapter_only_accepts_complete_json(monkeypatch, finish):
    """检验实际 HTTP 约定和解析逻辑，确认截断响应不能进入问答流程。"""
    client = httpx.AsyncClient

    def fake_response(request):
        """模拟模型的 HTTP 返回，核对请求没有工具权限或流式输出。"""
        data = json.loads(request.content)
        assert request.url.host == "127.0.0.1"
        assert data["stream"] is False and "tools" not in data
        assert data["response_format"] == {"type": "json_object"}
        return httpx.Response(200, json={"choices": [{"finish_reason": finish,
                              "message": {"content": '{"schema_version":1}'}}]})

    def local_transport(**options):
        """使用内存 HTTP 服务，保留客户端的其他真实配置。"""
        assert options["trust_env"] is False and options["follow_redirects"] is False
        return client(transport=httpx.MockTransport(fake_response), **options)

    monkeypatch.setattr(httpx, "AsyncClient", local_transport)
    model = LocalChatModel("http://127.0.0.1:11434/v1/chat/completions", "测试模型")
    if finish == "stop":
        assert model.complete("回复 JSON", {"todo": {}}, 3) == {"schema_version": 1}
    else:
        with pytest.raises(ChatModelError):
            model.complete("回复 JSON", {"todo": {}}, 3)


def _mock_deepseek(monkeypatch, handler):
    """替换 HTTP 传输，保留适配器的请求选项和解析代码。"""
    client = httpx.AsyncClient

    def simulated_connection(**options):
        """每次调用均在模拟服务完成，拒绝重定向。"""
        assert options["follow_redirects"] is False
        return client(transport=httpx.MockTransport(handler), **options)

    monkeypatch.setattr(httpx, "AsyncClient", simulated_connection)


@pytest.mark.parametrize("content, expected", [
    ('```json\n{"data":{}}\n```', None),
    ("", "empty_content"),
    ('{"data": ', "invalid_json"),
    ('说明文字 {"data":{}}', "invalid_json"),
    ('{"data":{}} {"needs_safety_review":true}', "invalid_json"),
])
def test_model_json_boundary(monkeypatch, content, expected):
    """允许整段代码围栏，拒绝截断、夹带文字或多个对象，避免绕过后续安全判断。"""
    def reply(request):
        """模拟 HTTP 正常结束但正文可能不符合约定的情况。"""
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]})

    _mock_deepseek(monkeypatch, reply)
    model = DeepSeekChatModel("test-only")
    if expected is None:
        assert model.complete("输出 JSON", {}, 3) == {"data": {}}
    else:
        with pytest.raises(chat_model.InvalidModelOutput) as caught:
            model.complete("输出 JSON", {}, 3)
        assert caught.value.code == expected


def test_recover_invalid_json_end_to_end(chat_app, monkeypatch):
    """用合成资料和模拟 HTTP 重现原问题，生成与复核各失败一次也能在五次调用内完成。"""
    app, path = chat_app
    import_knowledge(path, {"source_key": "mock", "title": "模拟教材",
                            "metadata": {"schema_version": 1, "allow_display": True, "allow_model": True,
                                         "purposes": ["knowledge"]},
                            "chunks": [{"locator": "第一节", "heading": "最大摄氧量", "applicable_events": [],
                                        "content": "提升最大摄氧量的方法需要结合训练基础选择。",
                                        "evidence_status": "verified"}]})
    stages = []

    def service(request):
        """仅在各步骤第一次请求时返回无效正文，复核时核对修复后的原文引用。"""
        data = json.loads(request.content)
        payload = json.loads(data["messages"][1]["content"])
        stage = "review" if "claims" in payload else "answer" if "evidence" in payload else "route"
        stages.append(stage)
        if stage == "route":
            result = _routing()
            result["data"]["knowledge_query"] = {"queries": ["最大摄氧量"], "events_m": []}
        elif stages.count(stage) == 1:
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "{"}}]})
        elif stage == "answer":
            ref = payload["evidence"][0]["evidence_id"]
            result = {"schema_version": 1, "status": "ok", "data": {"claims": [
                {"claim_key": "a", "text": "需要结合训练基础选择方法。", "fact_ids": [], "evidence_ids": [ref]}]}}
        else:
            assert payload["claims"][0]["evidence_ids"] == [payload["evidence"][0]["evidence_id"]]
            result = {"reviews": [{"claim_key": "a", "status": "supported"}]}
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
                                                      "message": {"content": json.dumps(result)}}]})

    _mock_deepseek(monkeypatch, service)
    chat_model.DEEPSEEK_ENV_PATH.write_text("DEEPSEEK_API_KEY=test-only", encoding="utf-8")
    with TestClient(app, base_url=BASE) as client:
        job = _status(client, _submit(client, "如何提升最大摄氧量"))
    assert stages == ["route", "answer", "answer", "review", "review"]
    assert job["result"]["final_report"]["outcome"] == "answered"
    assert job["result"]["citations"][0]["title"] == "模拟教材"


def test_many_claims_keep_reviewable_subset():
    """多余条目不能使整份结果失效，也不能让末尾的冲突编号逃过检查。"""
    from racecoach.application.coach_chat import _draft_claims, _supported

    items = [dict(claim_key=str(i), text="测试结论", evidence_ids=["K"]) for i in range(10)]
    response = {"schema_version": 1, "status": "ok", "data": {"claims": [*items, items[0]]}}
    claims, partial = _draft_claims(response, {"K": {}}, {})
    assert partial and [c["claim_key"] for c in claims] == list("12345678")
    assert _draft_claims(response, {"K": {}}, {"F1": "单课事实"}) == ([], True)
    reviews = [dict(claim_key=c["claim_key"], status="supported") for c in claims]
    reviews.append(dict(claim_key="1", status="unsupported"))
    assert _supported({"reviews": reviews}, claims) == claims[1:]


@pytest.mark.parametrize("allow_evidence", [False, True])
def test_deepseek_uses_key_on_next_question_and_obeys_source_access(chat_app, monkeypatch, allow_evidence):
    """提交新问题时读取密钥。仅发送允许模型使用且可展示的原文。"""
    app, path = chat_app
    _book(path, "仅本机", extra="本机资料不应发给模型")
    if allow_evidence:
        _book(path, "可以发送", model=True)
    calls = []
    key = "sk-fake-test-key"

    def service(request):
        """检查送往 DeepSeek 的请求，再模拟关键词、回答和复核。"""
        assert str(request.url) == "https://api.deepseek.com/chat/completions"
        assert request.headers["Authorization"] == f"Bearer {key}"
        payload = json.loads(request.content)
        assert payload["model"] == "deepseek-flash" and payload["thinking"] == {"type": "disabled"}
        assert payload["stream"] is False and "tools" not in payload
        data = json.loads(payload["messages"][1]["content"])
        assert "仅本机" not in str(data) and "本机资料不应发给模型" not in str(data)
        assert key not in str(data)
        if "evidence" not in data:
            calls.append("route")
            assert data["user_input"] == QUESTION
            result = _routing()
        elif "claims" not in data:
            calls.append("answer")
            assert [source["title"] for source in data["evidence"]] == ["可以发送"]
            result = {"schema_version": 1, "status": "ok", "data": {"claims": [
                {"claim_key": "c1", "text": "按动作记录组数和每组次数。", "fact_ids": [],
                 "evidence_ids": [data["evidence"][0]["evidence_id"]]},
            ]}}
        else:
            calls.append("review")
            assert [source["title"] for source in data["evidence"]] == ["可以发送"]
            result = {"reviews": [{"claim_key": "c1", "status": "supported"}]}
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
                                                     "message": {"content": json.dumps(result)}}]})

    _mock_deepseek(monkeypatch, service)
    with TestClient(app, base_url=BASE) as client:
        before = _status(client, _submit(client))["result"]
        assert "尚未启用模型" in before["final_report"]["missing"][0] and calls == []
        chat_model.DEEPSEEK_ENV_PATH.write_text(f"DEEPSEEK_API_KEY={key}\n", encoding="utf-8-sig")
        after = _status(client, _submit(client))["result"]
    assert key not in str(after)
    if allow_evidence:
        assert calls == ["route", "answer", "review"]
        assert after["final_report"]["summary"] == "按动作记录组数和每组次数。 [1]"
        assert after["citations"][0]["title"] == "可以发送"
        assert "deepseek-flash" in after["model_notice"]
    else:
        assert calls == ["route"]
        assert "允许发给模型" in after["final_report"]["missing"][0]


@pytest.mark.parametrize("status, hint", [(401, "API Key"), (402, "余额不足"), (429, "频率"), (503, "繁忙")])
def test_deepseek_recognizes_service_errors_without_exposing_key(monkeypatch, status, hint):
    """上游错误只公开预设提示，不展示接口正文或密钥。"""
    key = "sk-fake-test-error"

    def service(request):
        """模拟带敏感字符串的错误正文，验证它不会被采用。"""
        return httpx.Response(status, json={"error": key})

    _mock_deepseek(monkeypatch, service)
    model = DeepSeekChatModel(key)
    assert key not in repr(model)
    with pytest.raises(ChatModelError) as caught:
        model.complete("回复 JSON", {}, 2)
    assert hint in caught.value.help_text
    assert key not in caught.value.help_text


def test_save_rolls_back_and_stale_worker_cannot_publish(chat_app):
    """回执写入失败时不留下半条任务，过期的处理者也无法写结果。"""
    _, path = chat_app
    jobs = ChatJobs(path)
    with connect(path) as db:
        db.execute("""CREATE TRIGGER fail_chat BEFORE INSERT ON operation FOR EACH ROW BEGIN IF NEW.action='chat' THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='test failure'; END IF; END""")
    with pytest.raises(DatabaseError):
        jobs.enqueue(QUESTION, "rollback", "request")
    with connect(path) as db:
        assert db.execute("SELECT count(*) FROM job").fetchone() == (0,)
        db.execute("DROP TRIGGER fail_chat")
    job_id = jobs.enqueue(QUESTION, "rollback", "request")
    lease = jobs.claim(job_id)
    assert lease is not None and jobs.claim(job_id) is None
    with connect(path) as db:
        db.execute("UPDATE job SET lease_until='2000-01-01T00:00:00Z' WHERE id=%s", (job_id,))
    jobs.finish(lease, "succeeded", lambda db: pytest.fail("过期任务不能进入发布步骤"))
    assert jobs.get(job_id)["state"] == "queued"
    renewed = jobs.claim(job_id)
    assert renewed and renewed.token != lease.token
    jobs.finish(lease, "succeeded", lambda db: pytest.fail("旧执行者不能覆盖新任务"))
    assert jobs.get(job_id)["state"] == "running"


def test_conversation_history(chat_app):
    """历史逐页复核出处，旧版本不能删除新消息，删除后旧任务和提交编号失效。"""
    app, path = chat_app
    _book(path, "原文")
    url = "/api/v1/conversations"
    headers = {"Origin": BASE, "Idempotency-Key": uuid4().hex}
    with TestClient(app, base_url=BASE) as client:
        empty = client.post(url, headers=headers).json()
        assert client.post(url, headers=headers).json() == empty
        cid = empty["id"]
        header = {**headers, "Idempotency-Key": uuid4().hex}
        payload = {"text": QUESTION, "conversation_id": cid, "local_only": True}
        first = client.post("/api/v1/chat", json=payload, headers=header)
        assert first.status_code == 202 and first.json()["conversation_id"] == cid
        assert client.post("/api/v1/chat", json=payload, headers=header).json() == first.json()
        assert client.post("/api/v1/chat", json={"text": "第二问", "conversation_id": cid, "local_only": True},
                           headers=headers).status_code == 202
        target = url + "/" + cid
        history = target + "/messages"
        assert client.get(history, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        last = client.get(history + "?limit=2").json()
        assert [m["sequence_no"] for m in last["messages"]] == [3, 4]
        earlier = client.get(history + "?before_seq=3").json()
        assert earlier["messages"][1]["job"]["result"]["citations"]
        assert earlier["messages"][1]["content"] is None and "_audit" not in str(earlier)
        assert last["conversation"]["title"] == QUESTION and last["before_seq"] == 3
        withdraw_knowledge(path, "原文")
        assert "撤回" in client.get(history).text
        assert client.delete(target, headers={"Origin": BASE, "If-Match": "1"}).status_code == 409
        version = last["conversation"]["version"]
        assert client.delete(target, headers={"Origin": BASE, "If-Match": str(version)}).status_code == 200
        assert client.get(history).status_code == 404
        assert client.get("/api/v1/jobs/" + first.json()["job_id"]).status_code == 404
        assert client.post("/api/v1/chat", json=payload, headers=header).status_code == 409
        assert client.get(url).json()["items"] == []


def test_conversation_race_and_delete(chat_app):
    """两次不同提交只接收一次。删除正在执行的任务后，迟到的回答不得重新保存。"""
    from racecoach.storage import conversations
    from racecoach.storage.chat_safety import ChatConflict

    _, path = chat_app
    jobs = ChatJobs(path)
    cid = conversations.create(path, "create", "request")["id"]

    def send(key):
        """模拟同时从两个标签页提交。"""
        try:
            return jobs.enqueue(QUESTION, key, key, conversation_id=cid)
        except ChatConflict:
            return None

    with ThreadPoolExecutor(2) as pool:
        accepted = [j for j in pool.map(send, ["first", "second"]) if j]
    assert len(accepted) == 1
    lease = jobs.claim(accepted[0])
    assert lease
    conversations.delete(path, cid, 2)
    jobs.finish(lease, "succeeded", lambda db: {"final_report": {"summary": "迟到"}})
    assert jobs.get(accepted[0]) is None
    with connect(path) as db:
        assert not db.execute("SELECT 1 FROM conversation_message").fetchone()
        assert db.execute("SELECT input_json, checkpoint_json, result_json FROM job").fetchone() == (
            "{}", None, '{"deleted":true}')


def test_conversation_rollback_and_timeout(chat_app, monkeypatch):
    """写消息失败时任务不能单独提交，过期任务保留可读状态并释放会话。"""
    from racecoach.storage import conversations

    _, path = chat_app
    jobs = ChatJobs(path)

    def fail(*args):
        """模拟写入消息时发生数据库异常。"""
        raise DatabaseError()

    with monkeypatch.context() as patch:
        patch.setattr(conversations, "append", fail)
        with pytest.raises(DatabaseError):
            jobs.enqueue(QUESTION, "attempt", "request")
    assert not conversations.recent(path, 1, 20)["items"]
    with connect(path) as db:
        assert not db.execute("SELECT 1 FROM job").fetchone()
    result = jobs.submit(QUESTION, "attempt", "request")
    with connect(path) as db:
        db.execute("UPDATE job SET deadline_at='2000-01-01'")
    assert jobs.get(result["job_id"])["state"] == "failed"
    assert len(conversations.history(path, result["conversation_id"], 10, 5)["messages"]) == 2
    assert jobs.enqueue("再问", "again", "request", conversation_id=result["conversation_id"])


def test_conversation_upgrade(mysql_config):
    """构造只执行了首条升级语句的 v3 库，验证可续跑且原档案不变。"""
    from hashlib import sha256
    from racecoach.storage.database import MIGRATION, SCHEMA_VERSION, migrate, statements

    script = MIGRATION.read_text(encoding="utf-8")
    with connect(mysql_config) as db:
        for sql in statements(script):
            db.execute(sql)
        db.execute("INSERT INTO racecoach_schema(id,version,fingerprint) VALUES(1,3,%s)",
                   (sha256(script.encode()).hexdigest(),))
        db.execute("INSERT INTO profile VALUES(1,1,'Asia/Shanghai','clear',0,'{}')")
        db.execute(next(statements(MIGRATION.with_name("004_conversation.sql").read_text(encoding="utf-8"))))
    migrate(mysql_config)
    migrate(mysql_config)
    with connect(mysql_config) as db:
        assert db.execute("SELECT version FROM racecoach_schema").fetchone()[0] == SCHEMA_VERSION
        assert db.execute("SELECT timezone FROM profile").fetchone()[0] == "Asia/Shanghai"
