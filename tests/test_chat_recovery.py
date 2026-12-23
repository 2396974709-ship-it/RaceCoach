"""验证任务板、输入长度、选课接续、失联恢复与临时数据清理。模型使用本机替身。"""

import json
from datetime import datetime
from time import monotonic, sleep
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from racecoach.api.app import create_app
from racecoach.application import coach_chat
from racecoach.application.chat_context import ContextLimit, fit_request
from racecoach.storage.database import connect
from racecoach.storage.knowledge import withdraw_knowledge
from test_agent_baseline import Probe
from test_coach_chat import _book, _FakeModel, QUESTION
from test_session_analysis import BASE, Model, _manual, _ask, _source, QUESTION as ANALYSIS


def test_fit_twice_keeps_constraints():
    """两次请求均超出容量时，去重后仍有原问题、专项、末趟和引用。原数据保持不变。"""
    goal = "分析最后一趟" * 80
    raw = {"todo": {"goal": goal, "events_m": [800], "suggested_goal": goal},
           "user_input": goal, "evidence": [{"text": "不省略练习要求", "evidence_id": "E1"}]}
    for step in ["answering", "verifying"]:
        raw["todo"]["current_step"] = step
        data, size = fit_request("本次指令", raw, 10300)
        assert size <= 2300 and data["todo"] == {"goal": goal, "events_m": [800], "current_step": step}
        assert "user_input" not in data and data["evidence"] == raw["evidence"]
        assert raw["user_input"] == raw["todo"]["suggested_goal"] == goal
    with pytest.raises(ContextLimit):
        fit_request("必需指令" * 3000, raw, 32000)


def _row(path, job_id):
    """读取内部工作区，验证前端无法看到的字段。"""
    with connect(path) as db:
        row = db.execute("SELECT input_json,checkpoint_json,result_json,deadline_at FROM job WHERE id=%s",
                         (job_id,)).fetchone()
    return [json.loads(value) if value else None for value in row[:3]] + [row[3]]


@pytest.mark.parametrize("mode", ["startup", "withdraw", "unknown", "cancel", "budget"])
def test_worker_restart(mysql_config, monkeypatch, mode):
    """模拟草稿已保存或请求结果不明时服务退出。接管者重查权限，不能重复花费已完成的请求。"""
    path = mysql_config
    create_app(path)
    model = _FakeModel()
    model.release.set()
    monkeypatch.setattr(coach_chat, "configured_chat_model", lambda: model)
    _book(path, "双重授权", model=True)
    chat = coach_chat.CoachChat(path)
    job = chat.jobs.enqueue(QUESTION, "test", "submit", policy=chat.policy("question")["policy"],
                            consent=chat.settings()["consent"])
    original = model.complete

    def interrupt(instruction, data, seconds):
        """复核已登记但还没拿到响应，模拟进程退出。"""
        if "claims" in data:
            raise Interrupted()
        return original(instruction, data, seconds)

    class Interrupted(Exception):
        """绕过普通网络失败处理，模拟进程退出。"""

    monkeypatch.setattr(model, "complete", interrupt)
    with chat.jobs.worker(job) as lease:
        with chat.jobs.worker(job) as duplicate:
            assert duplicate is None
        with pytest.raises(Interrupted):
            chat._execute(lease)
    inputs, cp, result, deadline = _row(path, job)
    assert cp["calls"] == 3 and cp["next_step"] == "verifying"
    assert result is None and chat.get(job)["result"] is None
    assert inputs["task_id"] == job and cp["todo"]["completed_steps"] == ["routing", "retrieving", "answering"]
    monkeypatch.setattr(model, "complete", original)
    if mode == "withdraw":
        withdraw_knowledge(path, "双重授权")
    if mode == "cancel":
        assert chat.jobs.cancel(job)
    if mode == "budget":
        with connect(path) as db:
            db.execute("UPDATE job SET checkpoint_json=JSON_SET(checkpoint_json,'$.calls',5) WHERE id=%s", (job,))
    if mode == "startup":
        # 不轮询接口，确认仅启动服务就能找回尚未过期的任务。
        with TestClient(create_app(path), base_url=BASE):
            end = monotonic() + 5
            while not _row(path, job)[2] and monotonic() < end:
                sleep(0.05)
    else:
        coach_chat.CoachChat(path).run(job)
    inputs, cp, result, final_deadline = _row(path, job)
    assert inputs == {} and cp is None and deadline == final_deadline
    assert "无依据的草稿" not in str(result)
    assert "_audit" not in chat.get(job)["result"]
    if mode in ("startup", "unknown"):
        assert len(model.calls) == 3 and result["_audit"]["calls"] == 4
        assert "按动作记录" in result["final_report"]["summary"]
    else:
        assert len(model.calls) == 2 and "按动作记录" not in str(result)


@pytest.mark.parametrize("expired", [False, True])
def test_choice_memory(mysql_config, monkeypatch, expired):
    """等待期间仅保留必要信息。选课后沿用剩余时间、调用次数和原目标，过期后删除选项。"""
    path = mysql_config
    model = Model()
    monkeypatch.setattr(coach_chat, "configured_chat_model", lambda: model)
    with TestClient(create_app(path), base_url=BASE) as client:
        activity = str(uuid4())
        _manual(client, activity)
        _source(path, "教材", "力量训练可记录卧推组数和次数。")
        offer = _ask(client, {"text": ANALYSIS})
        parent = offer["job_id"]
        inputs, cp, result, _ = _row(path, parent)
        memory = result["_selection"]["memory"]
        assert not inputs and not cp and memory["calls"] == 1 and 0 < memory["remaining_ms"] <= 60000
        assert memory["task_id"] == parent and ANALYSIS not in str(memory)
        if expired:
            with connect(path) as db:
                db.execute("""UPDATE job SET result_json=JSON_SET(result_json,'$._selection.expires',
                              '2000-01-01T00:00:00Z') WHERE id=%s""", (parent,))
            public = client.get("/api/v1/jobs/" + parent).json()["result"]
            assert public["final_report"]["outcome"] == "expired" and "choices" not in public
        else:
            child = _ask(client, {"text": ANALYSIS, "previous_job_id": parent, "activity_id": activity,
                                  "consent": offer["result"]["consent"]})
            _, _, final, deadline = _row(path, child["job_id"])
            assert final["_audit"]["task_id"] == parent and final["_audit"]["calls"] == 3
            assert model.calls[1]["todo"]["completed_steps"] == ["routing", "selecting", "retrieving"]
            assert model.calls[2]["todo"]["open_items"] == ["verifying"]
            assert datetime.fromisoformat(deadline).tzinfo
        assert "_selection" not in _row(path, parent)[2]


def test_clarify_then_select_and_start_fresh(mysql_config, monkeypatch):
    """安全追问和选课共用任务编号。第二个独立问题看不到上一次的训练事实、进度和草稿。"""
    model = Probe()
    monkeypatch.setattr(coach_chat, "configured_chat_model", lambda: model)
    with TestClient(create_app(mysql_config), base_url=BASE) as client:
        activity = str(uuid4())
        _manual(client, activity)
        _source(mysql_config, "动作", "卧推可以按组次记录。")
        model.safety = "clarify"
        first = _ask(client, {"text": ANALYSIS})
        model.safety = "normal"
        second = _ask(client, {"text": ANALYSIS, "previous_job_id": first["job_id"], "safety_answer": "past",
                               "consent": first["result"]["consent"]})
        third = _ask(client, {"text": ANALYSIS, "previous_job_id": second["job_id"], "activity_id": activity,
                              "consent": second["result"]["consent"]})
        audit = _row(mysql_config, third["job_id"])[2]["_audit"]
        assert audit["task_id"] == first["job_id"] and audit["calls"] == 4
        assert model.calls[-1]["todo"]["completed_steps"][0] == "clarifying"
        fresh = _ask(client, {"text": "另外一堂课"})
        assert _row(mysql_config, fresh["job_id"])[2]["_audit"]["calls"] == 1
        assert not model.calls[-1]["todo"]["completed_steps"]
        assert ANALYSIS not in str(model.calls[-1]) and "facts" not in model.calls[-1]


def test_excess_input_is_not_sent(mysql_config, monkeypatch):
    """输入预算不足时只返回可读错误，不请求模型，也不会把草稿留在数据库。"""
    model = Model()
    monkeypatch.setattr(coach_chat, "configured_chat_model", lambda: model)
    monkeypatch.setenv("RACECOACH_CONTEXT_TOKENS", "8100")
    create_app(mysql_config)
    app = coach_chat.CoachChat(mysql_config)
    job = app.jobs.enqueue(QUESTION, "limit", "submit", policy=app.policy("question")["policy"],
                           consent=app.settings()["consent"])
    app.run(job)
    inputs, cp, result, _ = _row(mysql_config, job)
    assert inputs == {} and cp is None and not model.calls
    assert result["final_report"]["outcome"] == "context_limit" and result["_audit"]["calls"] == 0
