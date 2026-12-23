"""检查新版提示词的加载范围、示例与权限，不调用模型或读取运动员数据。"""

import json
import re
from pathlib import Path

import pytest

from racecoach.application import training_plan
from racecoach.application.chat_context import ContextLimit
from racecoach.application.plan_steps import PLAN_STEPS
from racecoach.application.skills import ROOT, SkillCatalog, SkillError
from racecoach.application.training_plan import PlanPrompts


def prepare(stage, data, **kwargs):
    """只提供任务和模拟输入，使用项目实际提示词。"""
    prompts = PlanPrompts(SkillCatalog(legacy=False), "test", ROOT)
    return prompts.prepare(stage, task={"events_m": [800]}, todo={"goal": "备赛"}, data=data, **kwargs)


@pytest.mark.parametrize("stage", PLAN_STEPS)
def test_new_step_reads_only_current_references(stage, monkeypatch):
    """每步示例必须可解析，原始同步数据和旧流程文件不进入请求。"""
    opened = []
    read = Path.read_text

    def tracked(path, *args, **kwargs):
        """记录实际读取的提示词，不采集请求内容。"""
        if path.parent.name == "references":
            opened.append(path.name)
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", tracked)
    _, data = prepare(stage, {"draft": {"status": "draft"}, "activities": ["private"], "history": ["private"]})
    assert tuple(opened) == PLAN_STEPS[stage].files
    assert list(data)[0] == "todo" and "private" not in str(data)
    text = (ROOT / "build-training-plan" / "references" / opened[-1]).read_text(encoding="utf8")
    samples = re.findall(r"~~~json(.*?)~~~", text, re.S)
    assert len(samples) >= 2 and all(isinstance(json.loads(s), dict) for s in samples)


def test_two_reviews_separate_inputs_and_recheck_permission(monkeypatch):
    """整体不看逐课明细，局部不看全周期，原引用和新检索均走复核权限。"""
    hit = dict(id="K1", scope="general", excerpt="原文", content_hash="private")

    def authorized(path, purpose, events, hits):
        """核对输入资料后模拟数据库返回去重结果。"""
        assert purpose == "review" and hits == [hit, hit]
        return [hit]

    monkeypatch.setattr(training_plan, "_sources", authorized)
    data = dict(sessions=["S1"], outline=["P1"], history_12w=[1], week_summaries=[2])
    for stage in ("review_sessions", "review_overview"):
        _, payload = prepare(stage, data, hits=(hit,), independent=(hit,))
        assert payload["original_ids"] == payload["independent_ids"] == ["K1"]
        assert len(payload["sources"]) == 1 and "content_hash" not in payload["sources"][0]
        assert ("sessions" in payload) == (stage == "review_sessions")
        for key in ("outline", "history_12w", "week_summaries"):
            assert (key in payload) == (stage == "review_overview")


def test_never_edit_active_or_silently_drop_oversized_input():
    """拒绝越权修改、错误资料入口及无法容纳的关键数据。"""
    with pytest.raises(SkillError):
        prepare("amend", {"draft": {"status": "active"}})
    with pytest.raises(SkillError):
        prepare("weekly_plan", {}, independent=({"id": "X"},))
    with pytest.raises(ContextLimit):
        prepare("fix_fields", {"affected_rows": ["超" * (16001)]})


@pytest.mark.parametrize("stage", ["outline", *PLAN_STEPS])
def test_shared_plan_capacity(stage, monkeypatch, caplog):
    """同一份请求跨步骤共享限制。记录各部分大小，不泄漏原文或运动员数据。"""
    from racecoach.application.chat_context import check_plan_request, request_size

    monkeypatch.delenv("RACECOACH_CONTEXT_TOKENS", raising=False)
    data = dict(stage=stage, athlete={"name": "个人测试内容"}, sources=["授权资料"], task={}, padding="")
    data["padding"] = "x" * (48000 - request_size("排课", data))
    assert check_plan_request("排课", data) == 48000
    with pytest.raises(ContextLimit, match="48001"):
        check_plan_request("排课!", data)
    assert stage in caplog.text and all(k in caplog.text for k in ("prompt_bytes", "sources", "athlete", "task"))
    assert "个人测试内容" not in caplog.text and "授权资料" not in caplog.text
    monkeypatch.setenv("RACECOACH_CONTEXT_TOKENS", "20000")
    with pytest.raises(ContextLimit, match="12000"):
        check_plan_request("排课", data)


def test_large_repair_does_not_drop_input(monkeypatch):
    """原来超过字段纠错上限的必要内容，只要公共容量足够就保持完整。"""
    monkeypatch.delenv("RACECOACH_CONTEXT_TOKENS", raising=False)
    rows = {"0": "依据" * 4100}
    _, payload = prepare("fix_fields", {"affected_rows": rows})
    assert payload["affected_rows"] == rows
