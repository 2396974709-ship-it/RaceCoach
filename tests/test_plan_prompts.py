"""验证训练计划的分层读取和实际请求，不访问用户数据或调用外部模型。"""

import json
import shutil
from pathlib import Path

import pytest

from racecoach.application.chat_context import ContextLimit
from racecoach.application.skills import ROOT, SkillCatalog, SkillError
from racecoach.application.training_plan import PlanPrompts


@pytest.fixture
def catalog(tmp_path):
    """使用独立副本，测试可修改指令而不影响项目文件。"""
    return SkillCatalog(shutil.copytree(ROOT, tmp_path / "skills"), legacy=False)


def _prepare(plan, stage, **kwargs):
    """用兼项任务组装一次请求，允许各场景提供不同的局部输入。"""
    return plan.prepare(stage, todo={"goal": "备赛"}, task={"events_m": [800, 1500]},
                        data=kwargs.pop("data", {}), **kwargs)


def test_button_and_step_reads(tmp_path, monkeypatch):
    """跟踪完整文件读取。启动只读文件头，之后只读取当前步骤允许的正文。"""
    opened = []
    read = Path.read_text

    def record(file, *args, **kwargs):
        """只记录项目内置文件，不保存文件内容。"""
        if file.is_relative_to(ROOT):
            opened.append(file.name)
        return read(file, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", record)
    catalog = SkillCatalog(legacy=False)
    assert not opened and set(catalog.entries) == {"knowledge", "diagnosis"}
    assert catalog.direct["plan"]["name"] == "build-training-plan"
    plan = PlanPrompts(catalog, "test", tmp_path)
    assert opened == ["SKILL.md"]
    opened.clear()
    assert "periodization" in plan.index()
    assert opened == ["index.md"]
    for stage, files in {
        "retrieval": ["index.md", "retrieval.md"],
        "outline": ["retrieval.md", "outline.md", "training-load.md", "periodization.md"],
        "recent": ["structure.md"],
        "select": ["retrieval.md", "select.md"],
        "assess": ["retrieval.md", "assess.md", "training-load.md", "recovery.md"],
        "schedule": ["schedule.md", "recovery.md"],
        "review": ["review.md"],
        "revise": ["revise.md"],
    }.items():
        opened.clear()
        _, payload = _prepare(plan, stage, data={"draft": {"status": "draft"}, "history": ["private"]})
        assert opened == files + ["common.md"]
        assert "history" not in payload
        assert ("draft" in payload) == (stage == "revise")


def test_conditional_examples_and_context(catalog, tmp_path):
    """按数据形态发送示例，切换步骤或完成分批后不携带原始分圈。"""
    plan = PlanPrompts(catalog, "test", tmp_path)
    data = {"activities": [{"schemes": [{}, {}]}], "weeks": [], "athlete": {}}
    prompt, _ = _prepare(plan, "recent", data=data)
    assert "#### multiple " in prompt and "#### single " not in prompt
    assert "## 制定提纲" not in prompt
    data["recent_training"] = {"key": [], "gaps": ["记录不足"]}
    prompt, payload = _prepare(plan, "outline", data=data)
    assert "## 制定提纲" in prompt and "#### multiple " not in prompt
    assert "activities" not in payload and payload["recent_training"] == data["recent_training"]
    prompt, payload = _prepare(plan, "schedule", data=data, topics=("strength", "strength"))
    assert prompt.count("## 如何理解力量记录") == 1 and "activities" not in payload
    assert "## 制定提纲" not in prompt and "## 如何选择训练周期资料" not in prompt
    _prepare(plan, "recent", data={"activities": [{"id": "A" * 30000}]})
    with pytest.raises(ContextLimit):
        _prepare(plan, "recent", data={"activities": [{"id": "A" * 48000}]})


def test_broken_plan_does_not_disable_chat(catalog):
    """排课说明缺失只影响按钮，旧版聊天也不会错误加载排课。"""
    (catalog.root / "build-training-plan/references/schedule.md").unlink()
    broken = SkillCatalog(catalog.root, legacy=False)
    assert "plan" in broken.disabled and len(broken.entries) == 2
    assert not SkillCatalog(catalog.root, legacy=True).direct
    with pytest.raises(SkillError):
        broken.select("plan", "test")


def test_duplicate_header_does_not_disable_chat(catalog):
    """排课文件头误用其他技能的名字时，只停用配置错误的流程。"""
    file = catalog.root / "build-training-plan/SKILL.md"
    file.write_text(file.read_text(encoding="utf8").replace("name: build-training-plan",
                                                           "name: diagnose-session"), encoding="utf8")
    broken = SkillCatalog(catalog.root, legacy=False)
    assert set(broken.disabled) == {"plan"}
    assert broken.select("diagnosis", "test").name == "diagnose-session"


def test_invalid_inputs(catalog, tmp_path):
    """禁止其他技能的步骤、越界主题、无关原文、重复版本和已启用的课表。"""
    plan = PlanPrompts(catalog, "test", tmp_path)
    for stage, kwargs in [
        ("answer", {}), ("schedule", {"topics": ("../common",)}),
        ("outline", {"independent": ({"id": "K1"},)}),
        ("review", {"hits": ({"id": "K1"}, {"id": "K1", "version": 2})}),
        ("outline", {"hits": tuple({"id": str(i)} for i in range(9))}),
        ("revise", {"data": {"draft": {"status": "active"}}}),
    ]:
        with pytest.raises(SkillError):
            _prepare(plan, stage, **kwargs)


def test_lap_example():
    """三趟跑的示例必须与分圈实测距离、秒数和恢复圈一致。"""
    text = (ROOT / "build-training-plan/references/structure.md").read_text(encoding="utf8")
    sample = text.split("#### multiple ")[1].split("#### single ")[0]
    inputs, result = [json.loads(line) for line in sample.splitlines() if line.startswith("{")]
    total, detail = inputs["activities"][0]["schemes"]
    key = result["recent_training"]["key"][0]
    laps = detail["laps"]
    assert key["scheme"] == detail["id"]
    assert total["laps"][0][1:] == [sum(row[k] for row in laps) for k in (1, 2)]
    assert [i for _, a, b in key["segments"] for i in range(a, b+1)] == [r[0] for r in laps]
    assert [(sum(row[1] for row in laps[a-1:b]), sum(row[2] for row in laps[a-1:b]))
            for role, a, b in key["segments"] if role == "work"] == [(301, 59), (300, 59), (302, 59)]


def test_business_input_limits(monkeypatch):
    """计划窗口独立于聊天，显式指定较小窗口时仍为输出和包装预留空间。"""
    from racecoach.application.chat_context import input_limit, capacity_tokens

    monkeypatch.delenv("RACECOACH_CONTEXT_TOKENS", raising=False)
    assert input_limit(capacity_tokens(), 6000) == 24000
    assert input_limit(capacity_tokens(planning=True), 6000, planning=True) == 48000
    monkeypatch.setenv("RACECOACH_CONTEXT_TOKENS", "20000")
    assert input_limit(capacity_tokens(planning=True), 6000, planning=True) == 12000
