"""循环压缩的边界、来源、恢复和并发测试。所有消息使用虚构内容和隔离 MySQL。"""

import json

import pytest

from racecoach.adapters.chat_model import ChatModelError, output_limit
from racecoach.api.app import create_app
from racecoach.application import chat_summary as compression, coach_chat
from racecoach.application.chat_history import History
from racecoach.storage import conversations
from racecoach.storage.database import connect
from racecoach.storage.knowledge import withdraw_knowledge
from test_chat_history import Dialogue
from test_chat_recovery import _row
from test_coach_chat import _book


def summary(*sources):
    """构造只保留一个训练主题的合法摘要。"""
    return {"topics": [{"text": "力量训练", "source_ids": list(sources)}], "user_constraints": [],
            "discussion_summary": [], "open_questions": [], "uncertainties": []}


def test_thresholds():
    """仅有大段近期内容不能再次压缩。超过八轮、输入过长和达到双阈值能独立触发。"""
    history = History(None, recent=[{"question": "新"}] * 3)
    history.summary = summary("M1")
    assert not compression.should_summarize(history, "", {}, 8001)
    history.earlier = [(2, [{"id": "M1", "question": "a"}])] * 5
    assert not compression.should_summarize(history, "", {}, 32000)
    assert compression.should_summarize(history, "", {}, 8001)
    history.earlier *= 2
    assert compression.should_summarize(history, "", {}, 32000)
    history.recent = [{"question": "a" * 4000}]
    history.earlier = [(2, [{"id": "M1", "question": "a"}])]
    assert not compression.should_summarize(history, "", {}, 32000)
    history.earlier[0][1][0]["question"] = "a" * 1500
    assert compression.should_summarize(history, "", {}, 32000)
    assert output_limit({"previous_summary": {}}) == 800
    assert output_limit({"evidence": []}) == 2000
    assert output_limit({"evidence": [], "claims": []}) == 6000


def test_prefix_and_sources():
    """摘要请求超长时只取最早能放下的连续整轮。拒绝跨批引用、错误结构和超长输出。"""
    history = History(None, earlier=[(4, [{"id": "M3", "question": "x" * 5000}]),
                                     (2, [{"id": "M1", "question": "早期问题"}, {"id": "M2", "answer": "回答"}])])
    history.early_sources = {"M1": [2, "a"], "M2": [2, "a"], "M3": [4, "b"]}
    payload, end = compression.summary_input(history, "指令", 4000)
    assert end == 2 and len(payload["messages"]) == 2
    assert compression.validated(summary("M1"), history, payload)
    for bad in [summary("M3"), summary("M8"), summary(), {}, summary("M1") | {"other": []},
                summary("M1") | {"topics": [{"text": "长" * 800, "source_ids": ["M1"]}]}]:
        assert not compression.validated(bad, history, payload)


class Interrupted(Exception):
    """模拟已外发但尚未接收结果时进程突然退出。"""


class Model(Dialogue):
    """模拟整理请求，其余步骤由已有的分类、生成和复核替身执行。"""

    mode = "normal"

    def __init__(self, path):
        """记录发送内容，便于验证压缩不含本轮或近期原文。"""
        super().__init__()
        self.path = path
        self.summaries = []

    def complete(self, instruction, data, seconds):
        """可在请求期间模拟用户删除、版本更新、权限撤回、网络失败或中断。"""
        if "previous_summary" not in data:
            return super().complete(instruction, data, seconds)
        self.summaries.append(data)
        assert "会话整理助手" in instruction
        if self.mode == "interrupt":
            raise Interrupted()
        if self.mode == "timeout":
            raise ChatModelError("摘要超时")
        if self.mode == "invalid":
            return summary("M999")
        if self.mode == "conflict":
            with connect(self.path) as db:
                db.execute("UPDATE conversation SET version=version+1")
        if self.mode == "withdraw":
            withdraw_knowledge(self.path, "依据")
        if self.mode == "delete":
            row = conversations.recent(self.path, 1, 1)["items"][0]
            conversations.delete(self.path, row["id"], row["version"])
        ids = [data["messages"][0]["id"]]
        if data["previous_summary"]:
            ids.append("M1")
        return summary(*ids)


@pytest.fixture
def prepared(mysql_config, monkeypatch):
    """先累积四轮，降低测试触发轮数以缩短集成测试时间。"""
    create_app(mysql_config)
    model = Model(mysql_config)
    monkeypatch.setattr(coach_chat, "configured_chat_model", lambda: model)
    monkeypatch.setattr(compression, "TURN_LIMIT", 3)
    _book(mysql_config, "依据", model=True)
    chat = coach_chat.CoachChat(mysql_config)
    cid = conversations.create(mysql_config, "create", "create")["id"]

    def enqueue(number):
        """按网页发送协议在指定会话内创建任务。"""
        return chat.jobs.enqueue(f"第{number}问力量训练", str(number), str(number), conversation_id=cid,
                                 policy=chat.policy("question")["policy"], consent=chat.settings()["consent"])

    for n in range(1, 5):
        job = enqueue(n)
        chat.run(job)
        assert chat.get(job)["result"]["final_report"]["outcome"] == "answered"
    assert not model.summaries
    return chat, model, cid, enqueue


def test_cycle(prepared, mysql_config):
    """滚动两次，旧摘要沿用，近期三轮与当前问题不参与整理，网页仍完整查看和删除。"""
    chat, model, cid, enqueue = prepared
    for n in (5, 6):
        job = enqueue(n)
        chat.run(job)
        public = chat.get(job)
        assert public["result"]["final_report"]["outcome"] == "answered"
        assert len(model.summaries) == n - 4
        request = model.summaries[-1]
        assert set(request) == {"previous_summary", "messages"} and len(request["messages"]) == 2
        assert request["messages"][0]["question"] == f"第{n-4}问力量训练"
        assert request["previous_summary"] == ({} if n == 5 else summary("M1"))
        route, answer, review = model.calls[-3:]
        assert len(route[1]["history"]) == 3 and "summary" in route[1]
        assert all("summary" not in data and "history" not in data for _, data in [answer, review])
        audit = _row(mysql_config, job)[2]["_audit"]
        assert audit["calls"] == 4 and audit["requests"]["summary"]["status"] == "saved"
        with connect(mysql_config) as db:
            state = conversations.summary_state(db, job)
            assert state["summarized_until"] == 2 * (n - 4)
            assert json.loads(state["summary_json"])["summary"] == route[1]["summary"]
        page = conversations.history(mysql_config, cid, 100, 50)
        assert len(page["messages"]) == n * 2 and page["conversation"]["version"] == public["conversation_version"]
    withdraw_knowledge(mysql_config, "依据")
    chat.run(enqueue(7))
    assert "summary" not in model.calls[-1][1] and "history" not in model.calls[-1][1]
    assert len(model.summaries) == 2


@pytest.mark.parametrize("mode", ["interrupt", "timeout", "invalid", "conflict", "withdraw", "delete"])
def test_failure(prepared, mysql_config, mode):
    """异常或竞争不写错误摘要，重启不重新压缩，删除后不能复活。"""
    chat, model, cid, enqueue = prepared
    job = enqueue(5)
    model.mode = mode
    if mode == "interrupt":
        with pytest.raises(Interrupted):
            chat.run(job)
        assert _row(mysql_config, job)[1]["calls"] == 1
    chat.run(job)
    assert len(model.summaries) == 1
    if mode == "delete":
        assert chat.get(job) is None and not conversations.recent(mysql_config, 1, 5)["items"]
        return
    with connect(mysql_config) as db:
        state = conversations.summary_state(db, job)
        assert state["summarized_until"] == 0 and state["summary_json"] is None
    if mode != "withdraw":
        assert chat.get(job)["result"]["final_report"]["outcome"] == "answered"
        assert _row(mysql_config, job)[2]["_audit"]["calls"] == 4


def test_default_ninth_turn_and_corruption(prepared, mysql_config, monkeypatch):
    """默认配置下第九轮完成后才按轮数触发。损坏的摘要不应出现在后续请求内。"""
    chat, model, cid, enqueue = prepared
    monkeypatch.setattr(compression, "TURN_LIMIT", 8)
    for n in range(5, 10):
        chat.run(enqueue(n))
        assert not model.summaries
    chat.run(enqueue(10))
    assert len(model.summaries) == 1 and len(model.summaries[0]["messages"]) == 12
    with connect(mysql_config) as db:
        db.execute("""UPDATE conversation SET summary_json=JSON_SET(summary_json,
                    '$.summary.topics[0].text','篡改内容') WHERE id=%s""", (cid,))
    chat.run(enqueue(11))
    assert "summary" not in model.calls[-3][1]
    assert "篡改内容" not in str(model.calls)


def test_budget_preserves_normal_steps(prepared, mysql_config):
    """进程恢复时只够识别、回答、复核三次调用时，跳过压缩。"""
    chat, model, _, enqueue = prepared
    job = enqueue(5)
    with chat.jobs.worker(job) as lease:
        lease.checkpoint["calls"] = 2
        chat._execute(lease)
    assert not model.summaries
    assert _row(mysql_config, job)[2]["_audit"]["calls"] == 5
    assert chat.get(job)["result"]["final_report"]["outcome"] == "answered"
