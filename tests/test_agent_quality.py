"""独立验收样例。只验证程序的筛选、拦截与状态转换，不用模拟模型评价语言质量。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import perf_counter

import pytest

from racecoach.api.app import create_app
from racecoach.application import coach_chat as chat
from racecoach.domain.knowledge import target_events
from racecoach.domain.session_analysis import session_context
from racecoach.storage.knowledge import import_knowledge
from racecoach.storage.knowledge_search import search_knowledge
from test_agent_baseline import _choice, _job, _post, _row, scenario
from test_session_analysis import _headers

# 问题、预先标注的核心词及可接受出处。专项和不同阶段故意用相同主题，防止只匹配关键词。
TOPICS = [
    ("乳酸阈值是什么", "乳酸阈值"), ("最大摄氧量是什么意思", "最大摄氧量"),
    ("赛前专项强度课怎么安排", "专项强度"), ("准备期怎么练力量耐力", "力量耐力"),
    ("什么是跑步经济性", "跑步经济性"), ("怎样安排间歇恢复", "间歇恢复"),
]
EVENTS = [800, 1500, 3000, 5000, 10000]


def _materials(path):
    """按项目、阶段标注合成片段。另放同主题异阶段和大量异项资料，测试排除和排序。"""
    chunks = []
    for event in EVENTS:
        for question, term in TOPICS:
            phase = "赛前" if "赛前" in question else "准备期" if "准备期" in question else ""
            chunks.append({"locator": f"{event}-{term}", "heading": term,
                           "content": f"{phase}{term}的记录方法，项目为{event}米。", "applicable_events": [event]})
            if phase:
                chunks.append({"locator": f"{event}-{term}-赛后", "content": f"赛后{term}。", "applicable_events": [event]})
    for n in range(12):
        chunks.append({"locator": f"干扰-{n}", "content": f"兼项练习的说明 {n}", "applicable_events": [800]})
    chunks.append({"locator": "另一项", "content": "兼项练习", "applicable_events": [1500]})
    import_knowledge(path, {"source_key": "评估", "title": "隔离样本", "metadata": {
        "schema_version": 1, "allow_display": True, "allow_model": True, "purposes": ["knowledge"]},
        "chunks": chunks})


def test_retrieval(mysql_config, record_property):
    """对固定搜索条件跑真实 MySQL，记录每题命中及耗时。未标注任何模型意图准确率。"""
    create_app(mysql_config)
    _materials(mysql_config)
    missing, elapsed = [], []
    for event in EVENTS:
        for question, term in TOPICS:
            original = f"备战{event}米，{question}"
            phase = next((p for p in ("赛前", "准备期") if p in original), None)
            start = perf_counter()
            hits = search_knowledge(mysql_config, [term], events_m=target_events(original), phase=phase,
                                    model_use=True, display_required=True)["data"]["hits"]
            elapsed.append(round((perf_counter() - start) * 1000, 2))
            expected = f"{event}-{term}"
            if expected not in {hit["locator"] for hit in hits[:8]}:
                missing.append(expected)
            assert all(hit["applicable_events"] == [event] and not hit["locator"].endswith("赛后") for hit in hits)
    record_property("retrieval", {"questions": len(elapsed), "missing": missing,
                                  "recall_at_8": 1 - len(missing) / len(elapsed), "ms": elapsed})
    assert 1 - len(missing) / len(elapsed) >= 0.85, missing
    hits = search_knowledge(mysql_config, ["兼项练习"], events_m=[800, 1500])["data"]["hits"]
    assert len(hits) == 8 and {event for hit in hits for event in hit["applicable_events"]} == {800, 1500}
    # 肌耐力与力量耐力是同一标签，先单测近义词，再用十个确实无来源的主题检查误召回。
    synonyms = search_knowledge(mysql_config, ["肌耐力"], events_m=[800], phase="准备期", allow_background=True)
    assert [h["locator"] for h in synonyms["data"]["hits"]] == ["800-力量耐力"]
    for term in ("坡跑", "交叉训练", "热适应", "海拔", "基础力量", "起跑", "步频", "跨栏", "摆臂", "补给"):
        result = search_knowledge(mysql_config, [term], events_m=[800], allow_background=True)
        assert result["status"] == "knowledge_gap" and not result["data"]["hits"]


@pytest.mark.parametrize("bad", ["wrong_source", "wrong_fact", "missing", "duplicate", "partial"])
@pytest.mark.parametrize("unit", ["米", "秒", "组", "次"])
def test_reference_failures(bad, unit):
    """二十次错误输入必须全部拦住，同时保留独立的有效结论。"""
    valid = dict(claim_key="v", text="记录为{fact:F1}", fact_ids=["F1"], evidence_ids=["K"])
    other = {**valid, "claim_key": "x"}
    if bad == "wrong_source":
        other["evidence_ids"] = ["other"]
    if bad == "wrong_fact":
        other["fact_ids"] = ["F2"]
    draft = {"schema_version": 1, "status": "ok", "data": {"claims": [valid, other]}}
    claims, _ = chat._draft_claims(draft, {"K": {}}, {"F1": "六" + unit})
    reviews = [{"claim_key": "v", "status": "supported"}]
    if bad != "missing":
        reviews.append({"claim_key": "x", "status": "partial" if bad == "partial" else "supported"})
    if bad == "duplicate":
        reviews.append({"claim_key": "x", "status": "unsupported"})
    assert [claim["claim_key"] for claim in chat._supported({"reviews": reviews}, claims)] == ["v"]


def test_mixed_training():
    """混合课优先用户提到的动作，最多五种搜法，兼顾问题主题、目标、动作和类别。"""
    row = _row({"kind": "strength", "strength_goal": "power", "strength_sets": [
        dict(exercise_key="bench_press", set_count=2, reps_per_set=5, added_weight_g=0)],
        "conditioning_blocks": [dict(drill_key="frog_jumps", set_count=2, reps_per_set=4)]})
    facts, terms = session_context(row, "蛙跳的训练负荷怎样", ["训练负荷"])
    assert terms == ["训练负荷", "蛙跳", "爆发力", "卧推", "力量训练"]
    assert "负重 0 公斤" in str(facts) and "蛙跳" in str(facts)


def test_local_and_consent(scenario):
    """本机搜索不调用模型，原话授权不能替代指标授权，拒绝后原选项仍可用。"""
    client, model = scenario
    result = client.post("/api/v1/chat", headers=_headers(), json={"text": "乳酸阈值", "local_only": True})
    assert result.status_code == 202 and not model.calls
    choice = _choice(client)
    token = client.get("/api/v1/chat/settings").json()["consent"]
    assert _post(client, **{**choice, "consent": token}).status_code == 409
    assert len(model.calls) == 1
    assert _job(client, **choice)["result"]["citations"]


def test_pause_during_answer(scenario, monkeypatch):
    """草稿在途时暂停再解除，不能继续发起复核，也不能发布旧结论。"""
    client, model = scenario
    choice = _choice(client)
    ready, release = Event(), Event()
    complete = model.complete

    def slow_answer(instruction, data, seconds):
        """让主线程在生成草稿与发起复核之间切换状态。"""
        reply = complete(instruction, data, seconds)
        ready.set()
        assert release.wait(10)
        return reply

    monkeypatch.setattr(model, "complete", slow_answer)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(_job, client, **choice)
        try:
            assert ready.wait(10)
            epoch = client.get("/api/v1/chat/settings").json()["epoch"]
            for action in ("pause", "resume"):
                epoch = client.post("/api/v1/safety/" + action, headers=_headers(),
                                    json={"epoch": epoch}).json()["epoch"]
        finally:
            release.set()
        outcome = future.result()["result"]
    assert len(model.calls) == 2 and outcome["final_report"]["outcome"] == "stale"
    assert "observations" not in outcome and not outcome.get("citations")


def test_ambiguous_once(scenario):
    """仍有歧义时结束本次，既不无限追问也不自动暂停。"""
    client, model = scenario
    model.safety = "clarify"
    first = _job(client)
    answer = _job(client, previous_job_id=first["job_id"], consent=first["result"]["consent"], safety_answer="quote")
    assert answer["result"]["final_report"]["outcome"] == "safety"
    assert client.get("/api/v1/chat/settings").json()["safety_state"] == "clear"


def test_workflow_metrics(scenario, monkeypatch, record_property):
    """批量回放已标注的模型分流结果，验证暂停写入和普通问答互不污染。"""
    client, model = scenario
    elapsed = []
    calls = 0

    def route(instruction, data, seconds):
        """固定分流结果，避免使用真实模型误把接口测试当作识别能力测试。"""
        nonlocal calls
        calls += 1
        assert "facts" not in data and "evidence" not in data
        return {"schema_version": 1, "status": "ok", "data": {
            "safety": model.safety, "route": "knowledge",
            "knowledge_query": {"queries": ["鱼跃练习"], "events_m": [], "phase": None}}}

    monkeypatch.setattr(model, "complete", route)
    # 没有可用资料的普通问答应正常返回缺项。穿插暂停与手动解除以检查版本。
    for n in range(35):
        blocked = n < 30 and n % 2 == 0
        model.safety = "pause" if blocked else "normal"
        start = perf_counter()
        report = _job(client)["result"]["final_report"]
        elapsed.append(round((perf_counter() - start) * 1000, 2))
        assert report["outcome"] == ("paused" if blocked else "knowledge_gap")
        state = client.get("/api/v1/chat/settings").json()
        assert state["safety_state"] == ("paused" if blocked else "clear")
        if blocked:
            assert client.post("/api/v1/safety/resume", json={"epoch": state["epoch"]},
                               headers=_headers()).is_success
    assert calls == 35
    record_property("workflow", {"pause": 15, "normal": 20, "mock_calls": calls,
                                 "ms": elapsed, "tokens": None, "cost": None})


def test_render_supported():
    """三十条合成训练事实经占位符、独立复核结果和输出筛选后仍与原值一致。"""
    for n in range(1, 31):
        fact = f"卧推，第 {n} 组，每组 {n % 8 + 1} 次"
        draft = {"schema_version": 1, "status": "ok", "data": {"claims": [
            {"claim_key": "a", "text": "{fact:F1}。", "fact_ids": ["F1"], "evidence_ids": ["K"]}]}}
        claims, incomplete = chat._draft_claims(draft, {"K": {}}, {"F1": fact})
        approved = chat._supported({"reviews": [{"claim_key": "a", "status": "supported"}]}, claims)
        assert not incomplete and approved[0]["text"] == fact + "。"


def test_partial_event_coverage(mysql_config, monkeypatch):
    """兼项只查到其中一项时，拦住借用另一项目出处的结论，并说明缺哪一项。"""
    from fastapi.testclient import TestClient
    from test_session_analysis import BASE, Model

    create_app(mysql_config)
    import_knowledge(mysql_config, {"source_key": "专项", "title": "专项", "metadata": {
        "schema_version": 1, "allow_display": True, "allow_model": True, "purposes": ["knowledge"]},
        "chunks": [{"locator": "专项", "content": "专项强度课例", "applicable_events": [800]}]})

    class OneEvent(Model):
        """故意把专项原文同时用于两个项目，甚至让复核全部通过。"""

        def complete(self, instruction, data, seconds):
            """确保复核前已剔除无依据的项目。"""
            if "evidence" not in data:
                return {"schema_version": 1, "status": "ok", "data": {
                    "route": "knowledge", "safety": "normal",
                    "knowledge_query": {"queries": ["专项强度"], "events_m": [800]}}}
            assert data["todo"]["missing_events_m"] == [1500]
            if "claims" in data:
                assert len(data["claims"]) == 1
                return {"reviews": [{"claim_key": "800", "status": "supported"}]}
            ref = data["evidence"][0]["evidence_id"]
            return {"schema_version": 1, "status": "ok", "data": {"claims": [
                dict(claim_key=str(m), text=f"{m}米有专项课例", fact_ids=[], evidence_ids=[ref])
                for m in (800, 1500)]}}

    monkeypatch.setattr(chat, "configured_chat_model", OneEvent)
    with TestClient(create_app(mysql_config), base_url=BASE) as client:
        token = client.get("/api/v1/chat/settings").json()["consent"]
        job = client.post("/api/v1/chat", headers=_headers(),
                          json={"text": "800和1500米专项强度课例", "consent": token}).json()
        report = client.get("/api/v1/jobs/" + job["job_id"]).json()["result"]["final_report"]
        assert report["outcome"] == "partial" and "1500" not in report["summary"]
        assert "1500" in str(report["missing"]) and "800米" in report["summary"]


def test_last_bout():
    """真实的末趟取原工作段。仅有分圈或整组均值时明确缺项。"""
    from racecoach.domain.session_analysis import MISSING_LAST_BOUT

    ids = [str(n) for n in range(55)]
    blocks = [dict(work_block_id=k, distance_m=150, duration_ms=20000 + int(k), recovery_ms=None) for k in ids]
    row = _row({"kind": "run", "work_blocks": blocks, "sprint_groups": [
        {"purpose": "event_speed", "work_block_ids": ids}]})
    facts, terms = session_context(row, "最后一趟如何", ["恢复"])
    assert "专项速度" in terms and "第 55 趟，150 米，20.054 秒" in str(facts)
    assert MISSING_LAST_BOUT not in facts.values()
    unknown = _row({"kind": "run", "sprint_groups": [{"reps": 6, "distance_m_per_rep": 150}]})
    assert MISSING_LAST_BOUT in session_context(unknown, "最后一趟如何", ["恢复"])[0].values()


def test_key_rotation():
    """同一云端地址和名称下切换密钥，旧确认失效，授权说明不含密钥。"""
    from racecoach.adapters.chat_model import DeepSeekChatModel
    from racecoach.application.chat_policy import permission

    before = permission(DeepSeekChatModel("fake-key-old"), "analysis", "力量")
    after = permission(DeepSeekChatModel("fake-key-new"), "analysis", "力量")
    assert before["policy"] != after["policy"] and "fake-key" not in str(before)
    assert "心率" not in before["fields"]


def test_safety_answer_current(scenario):
    """确认本人当前风险后在本机暂停，不再把这条确认送给模型。"""
    client, model = scenario
    model.safety = "clarify"
    job = _job(client)
    response = _job(client, previous_job_id=job["job_id"], consent=job["result"]["consent"],
                    safety_answer="current")
    assert response["result"]["final_report"]["outcome"] == "paused" and len(model.calls) == 1


def test_repetition_scope(scenario, monkeypatch):
    """只说单趟距离时，不让模型把它偷偷放回比赛项目条件。"""
    client, model = scenario
    complete = model.complete
    from racecoach.application import agent_tools
    search = agent_tools.search_knowledge
    scopes = []

    def wrong_event(instruction, data, seconds):
        """故意把工作段误报为目标项目。"""
        response = complete(instruction, data, seconds)
        if "evidence" not in data:
            response["data"]["knowledge_query"]["events_m"] = [800]
        return response

    def track(db, queries, **options):
        """记录实际数据库查询条件并照常查资料。"""
        scopes.append(options["events_m"])
        return search(db, queries, **options)

    monkeypatch.setattr(model, "complete", wrong_event)
    monkeypatch.setattr(agent_tools, "search_knowledge", track)
    question = "分析昨天的6个800米"
    token = client.get("/api/v1/chat/settings").json()["consent"]
    offer = client.post("/api/v1/chat", headers=_headers(), json={"text": question, "consent": token}).json()
    result = client.get("/api/v1/jobs/" + offer["job_id"]).json()["result"]
    response = client.post("/api/v1/chat", headers=_headers(), json={
        "text": question, "previous_job_id": offer["job_id"], "consent": result["consent"],
        "activity_id": result["choices"][0]["activity_id"]})
    assert response.is_success and scopes == [[]]
