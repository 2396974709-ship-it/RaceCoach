"""第二阶段验收。用隔离库核对工具权限、历史读取、撤回与取消的并发行为。"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from threading import Event
from uuid import uuid4

import pytest

from racecoach.api.app import create_app
from racecoach.application.agent_tools import AgentTools, REGISTRY, describe
from racecoach.storage.chat_jobs import ChatJobs, ChatExpired
from racecoach.storage.database import connect
from racecoach.storage.knowledge_search import search_knowledge
from racecoach.storage.session_analysis import candidates, selected_row
from racecoach.storage.sync_jobs import Lease
from test_agent_baseline import _choice, _post, scenario
from test_coach_chat import _book
from test_session_analysis import BASE, DAY, QUESTION, _headers, _manual


def test_registry_permissions(mysql_config):
    """越权、输入注入、阶段不符、伪造执行凭证、预算耗尽和撤销执行权均须拦截。"""
    create_app(mysql_config)
    assert set(REGISTRY) == {"get_profile", "query_activities", "compute_metrics",
                             "search_knowledge", "check_citations"}
    jobs = ChatJobs(mysql_config)
    job = jobs.enqueue("力量训练", "submit", "request", local_only=True)
    lease = jobs.claim(job)
    tools = AgentTools(mysql_config, lease, lambda: True)
    _book(mysql_config, "本机资料")
    params = dict(queries=["力量训练"], events_m=[800], phase=None)
    with connect(mysql_config) as db:
        for name in ("check_plan", "pause", "compute_metrics", "query_activities", "search_knowledge"):
            reply = tools.invoke(name, db)
            assert reply["code"] == "forbidden" and not reply["retryable"] and not reply["data"]
        fake = AgentTools(mysql_config, Lease(job, "wrong", lease.inputs), lambda: True)
        assert fake.invoke("get_profile", db)["code"] == "forbidden"
        assert tools.invoke("get_profile", db, profile_id=2)["code"] == "invalid_args"
        assert set(tools.read("get_profile", db)) == {"today", "safety_state", "epoch"}
        jobs.advance(lease, "retrieving", {})
        for key in ("purpose", "model_use", "db_path", "profile_id", "account_ref"):
            invalid = tools.invoke("search_knowledge", db, **params, **{key: "other"})
            assert invalid["field"] == key and invalid["code"] == "invalid_args"
        expected = search_knowledge(mysql_config, **params, prefer_verified=True)["data"]["hits"]
        result = tools.read("search_knowledge", db, **params)
        assert expected and result == {"hits": expected, "model_use": False}
        assert tools.invoke("search_knowledge", db, **params)["code"] == "forbidden"
        for _ in range(3):
            assert tools.read("check_citations", db) == {"hits": expected, "rejected": {}}
        assert jobs.cancel(job) and jobs.cancel(job)
        assert tools.invoke("check_citations", db)["code"] == "forbidden"
        with pytest.raises(ChatExpired):
            jobs.advance(lease, "verifying", {})
        jobs.finish(lease, "succeeded", lambda db: pytest.fail("已取消的任务不能发布"))
        assert jobs.get(job)["state"] == "canceled"


def test_summary_and_scope(mysql_config):
    """新旧候选一致。摘要不取训练详情，用户确认前不能计算指标或指定另一堂课。"""
    from fastapi.testclient import TestClient

    with TestClient(create_app(mysql_config), base_url=BASE) as client:
        _manual(client, str(uuid4()))
    jobs = ChatJobs(mysql_config)
    lease = jobs.claim(jobs.enqueue(QUESTION, "q", "r", policy="sample", consent=_token()))
    tools = AgentTools(mysql_config, lease, lambda: True)
    filters = {"day": DAY, "period": None, "kind": "strength"}
    with connect(mysql_config) as db:
        today = tools.read("get_profile", db)["today"]
        jobs.advance(lease, "selecting", {})
        assert tools.invoke("query_activities", db, filters={**filters, "activity_id": "x"})["code"] == "invalid_args"
        actual = tools.read("query_activities", db, filters=filters)
        summary, choices = candidates(db, filters, date.fromisoformat(today))
        assert actual == {"summary": summary, "choices": choices}
        row = selected_row(db, choices[0]["snapshot"], summary=True)
        assert not {"data_json", "supplement_json"} & set(row.keys())
        assert tools.invoke("compute_metrics", db)["code"] == "forbidden"


def _token():
    """新建档案的测试服务确认值，初始安全版本为零。"""
    from racecoach.storage.chat_jobs import consent_for
    return consent_for("sample", 0)


def test_revoke_pending_confirmation(scenario):
    """跨站不能取消。用户撤回后，旧选课即便携带正确确认值也不能重放。"""
    client, model = scenario
    choice = _choice(client)
    url = "/api/v1/chat/" + choice["previous_job_id"] + "/cancel"
    assert client.post(url, headers={"Origin": "https://other.invalid"}).status_code == 403
    for _ in range(2):
        assert client.post(url, headers=_headers()).json()["state"] == "canceled"
    assert _post(client, **choice).status_code == 409 and len(model.calls) == 1


def test_cancel_in_flight(scenario, monkeypatch):
    """生成草稿时取消。旧执行者不得再发复核、交付结果或通过重试创建另一任务。"""
    client, model = scenario
    choice = _choice(client)
    started, release = Event(), Event()
    complete = model.complete

    def delayed(instruction, data, seconds):
        """让请求停在已收到个人指标、尚未返回草稿的位置。"""
        result = complete(instruction, data, seconds)
        started.set()
        assert release.wait(10)
        return result

    monkeypatch.setattr(model, "complete", delayed)
    options = dict(headers=_headers(), json={"text": QUESTION, **choice})
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.post, "/api/v1/chat", **options)
        try:
            assert started.wait(10)
            job = client.post("/api/v1/chat", **options).json()["job_id"]
            assert client.post(f"/api/v1/chat/{job}/cancel", headers=_headers()).is_success
        finally:
            release.set()
        assert pending.result().json()["job_id"] == job
    result = client.get("/api/v1/jobs/" + job).json()
    assert len(model.calls) == 2 and result["state"] == "canceled"
    assert "卧推" not in str(result) and "observations" not in result["result"]


def test_rebind_before_analysis(mysql_config, monkeypatch):
    """高驰换绑后，旧候选不能查看或提交，原记录也不能进入模型。"""
    from fastapi.testclient import TestClient
    from racecoach.application import coach_chat
    from racecoach.storage.coros import save_connection
    from racecoach.storage.coros_sync import SyncStorage
    from test_agent_baseline import Probe

    model = Probe()
    monkeypatch.setattr(coach_chat, "configured_chat_model", lambda: model)
    with TestClient(create_app(mysql_config), base_url=BASE) as client:
        save_connection(mysql_config, "first", "mock", {"fetched_at": DAY + "T12:00:00.000Z"})
        with connect(mysql_config) as db:
            db.begin_write()
            SyncStorage._save_activity(db, "first", {
                "external_id": "only-first", "timezone": "Asia/Shanghai", "local_date": DAY,
                "starts_at": DAY + "T01:00:00.000Z", "ends_at": DAY + "T01:30:00.000Z",
                "distance_m": None, "duration_ms": 1800000, "data": {
                    "schema_version": 1, "kind": "strength", "sport_name": "力量", "segments": []}})
        choice = _choice(client)
        save_connection(mysql_config, "second", "mock", {"fetched_at": DAY + "T13:00:00.000Z"})
        old = client.get("/api/v1/jobs/" + choice["previous_job_id"]).json()["result"]
        assert old["final_report"]["outcome"] == "stale" and "choices" not in old
        assert _post(client, **choice).status_code == 409 and len(model.calls) == 1


def test_revoke_before_review(mysql_config, monkeypatch):
    """原文在草稿生成后撤回时，不能再次发给复核模型，也不能显示草稿。"""
    from fastapi.testclient import TestClient
    from racecoach.application import coach_chat
    from racecoach.storage.knowledge import withdraw_knowledge
    from test_agent_baseline import Probe, _job
    from test_session_analysis import _source

    model = Probe()
    complete = model.complete

    def withdraw_after_draft(instruction, data, seconds):
        """模拟模型返回草稿前，用户撤回它刚才引用的资料。"""
        reply = complete(instruction, data, seconds)
        if "evidence" in data:
            withdraw_knowledge(mysql_config, "测试资料")
        return reply

    monkeypatch.setattr(model, "complete", withdraw_after_draft)
    monkeypatch.setattr(coach_chat, "configured_chat_model", lambda: model)
    with TestClient(create_app(mysql_config), base_url=BASE) as client:
        _manual(client, str(uuid4()))
        _source(mysql_config, "测试资料", "卧推可记录组数和次数。")
        result = _job(client, **_choice(client))["result"]
        assert len(model.calls) == 2 and result["citations"] == []
        assert "所记录的练习量" not in str(result) and "observations" in result


def test_tool_descriptions():
    """每个工具和业务参数都能查到说明，空白描述不能注册，未开放工具不可查询。"""
    for name, spec in REGISTRY.items():
        info = describe(name)
        assert info["name"] == name and info["description"] == spec.description.strip()
        schema = info["parameters"]
        for model in (schema, *schema.get("$defs", {}).values()):
            for prop in model["properties"].values():
                assert prop["description"].strip()
        with pytest.raises(ValueError):
            replace(spec, description="   ")
    with pytest.raises(KeyError):
        describe("check_plan")
