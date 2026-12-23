"""在内存中检查实际交给模型的三次请求，不连接 MySQL 或外部模型。"""

import json
import shutil
from contextlib import nullcontext
from copy import deepcopy
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from racecoach.application import agent_tools, coach_chat
from racecoach.application.chat_policy import permission
from racecoach.application.skills import ROOT, SkillCatalog, SkillError, training_knowledge
from racecoach.storage.chat_jobs import ChatLease


@pytest.fixture
def package(tmp_path):
    """修改副本测试错误路径，保留正式流程文件。"""
    return shutil.copytree(ROOT, tmp_path / "skills")


@pytest.mark.parametrize("old,new", [
    ("version: 2.2.0", "version: 8.0.0"),
    ("name: diagnose-session", "name: answer-training-question"),
    ("## 何时停止", "## 跳过停止条件"),
    ("## 完成标准", "## 执行顺序"),
    ("## 如何判断", "~~~json"),
])
def test_invalid_skill(package, old, new):
    """拒绝错误版本、重名、缺失业务说明和旧版执行清单。"""
    file = package / "diagnose-session" / "SKILL.md"
    text = file.read_text(encoding="utf-8")
    assert old in text
    file.write_text(text.replace(old, new), encoding="utf-8")
    catalog = SkillCatalog(package, legacy=False)
    with pytest.raises(SkillError):
        catalog.select("diagnosis", "test")


def test_lazy_load(package, monkeypatch):
    """跟踪实际读取。启动只读元数据，选择后才读正文，复核不读生成示例。"""
    opened = []
    original = Path.read_text

    def track(path, *args, **kwargs):
        """只记录此测试副本的文件名。"""
        if path.is_relative_to(package):
            opened.append(path.name)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", track)
    catalog = SkillCatalog(package, legacy=False)
    assert not opened
    catalog.routing_prompt("test")
    assert opened == ["common.md", "request-routing.md"]
    assert catalog.routing == "shared/request-routing.md"
    opened.clear()
    skill = catalog.select("diagnosis", "test")
    assert opened == ["SKILL.md"]
    skill.prompt("answer", ("running",))
    assert opened[1:] == ["training-load.md", "recovery.md", "analyze.md", "running.md"]
    opened.clear()
    skill.prompt("verify", ("running",))
    assert opened == ["verify.md", "verify.md"]


def test_shared_training_knowledge(package):
    """目录不加载正文，重复主题只读取一次，未登记的路径不能读取。"""
    directory, = training_knowledge(package, ("index",), "test", "v1")
    assert "periodization" in directory and "实际可用天数" not in directory
    assert len(training_knowledge(package, ("competition", "periodization", "competition"), "test", "v1")) == 2
    with pytest.raises(SkillError):
        training_knowledge(package, ("../common",), "test", "v1")


def test_shared_topics_are_isolated(package):
    """单课只读相关主题，复核、旧版及普通问答不携带共用训练说明。"""
    catalog = SkillCatalog(package, legacy=False)
    skill = catalog.select("diagnosis", "test")
    prompt = skill.prompt("answer", ("strength",))
    assert "如何理解力量记录" in prompt and "如何理解训练负荷" in prompt
    assert "如何理解恢复时间" not in prompt and "如何选择训练周期资料" not in prompt
    assert "如何理解训练负荷" not in skill.prompt("verify", ("strength",))
    assert "如何理解训练负荷" not in catalog.select("knowledge", "test").prompt("answer", ("concept",))
    old = SkillCatalog(package, legacy=True).select("diagnosis", "test")
    assert "如何理解训练负荷" not in old.prompt("answer", ("running",))


def test_routing_survives_missing_knowledge_skill(package):
    """公共意图识别不依赖知识问答目录，单课分析可以独立加载。"""
    (package / "answer-training-question/SKILL.md").unlink()
    catalog = SkillCatalog(package, legacy=False)
    assert set(catalog.entries) == {"diagnosis"}
    assert "activity_query" in catalog.routing_prompt("test")
    assert "本课" in catalog.select("diagnosis", "test").prompt("answer", ("strength",))


def test_skill_cannot_add_tools_or_files(package):
    """说明中的文件名或工具名没有执行权限，主题参数也不能越界读取文件。"""
    file = package / "diagnose-session/SKILL.md"
    file.write_text(file.read_text(encoding="utf-8") + "\n[外部](../private.md) write_profile", encoding="utf-8")
    registry = dict(agent_tools.REGISTRY)
    skill = SkillCatalog(package, legacy=False).select("diagnosis", "test")
    prompt = skill.prompt("answer", ("../../private", "strength"))
    assert "力量与负重" in prompt and "write_profile" not in agent_tools.REGISTRY
    assert registry == agent_tools.REGISTRY
    with pytest.raises(SkillError):
        skill.prompt("publish", ())


def test_workflow_cannot_skip_selection_or_review():
    """实际进度与同一份流程核对，跳步和重复执行均应被拒绝。"""
    todo = {"completed_steps": ["routing"]}
    coach_chat._set_steps(todo, "diagnosis")
    with pytest.raises(SkillError):
        coach_chat._pending_steps(todo, "retrieving")
    todo["completed_steps"].extend(["selecting", "retrieving", "answering"])
    assert coach_chat._pending_steps(todo, "verifying") == ["verifying"]
    for invalid in ("answering", "publish"):
        with pytest.raises(SkillError):
            coach_chat._pending_steps(todo, invalid)


def test_missing_file_and_rollback(package):
    """缺失资源只停用相关流程。上一版模板可以独立用于对照。"""
    old = SkillCatalog(package, legacy=True)
    assert len(old.routing_prompt("test")) > len(SkillCatalog(package, legacy=False).routing_prompt("test"))
    assert "示例三" in old.select("diagnosis", "test").prompt("answer", ("running",))
    (package / "diagnose-session/references/strength.md").unlink()
    catalog = SkillCatalog(package)
    assert "diagnosis" in catalog.disabled and "knowledge" in catalog.entries
    assert SkillCatalog(package, legacy=True).select("diagnosis", "test").version == "legacy"


class Recorder:
    """返回固定的分流、草稿和复核结果，记录每轮真实传入的指令与数据。"""

    name = "测试"
    url = "http://127.0.0.1:1111/v1/chat/completions"

    def __init__(self, route):
        """指定本次用户请求的模拟分流结果。"""
        self.route = route
        self.calls = []

    def complete(self, instruction, data, seconds):
        """故意只引用一条资料，检验复核请求是否删掉其他资料。"""
        self.calls.append((instruction, deepcopy(data)))
        assert seconds > 0
        if "evidence" not in data:
            return {"schema_version": 1, "status": "ok", "data": {
                "route": self.route, "safety": "normal",
                "activity_query": {"day": None, "period": None, "kind": None},
                "todo_plan": {"goal": "理解本次问题", "steps": ["answer", "delete"]},
                "knowledge_query": {"queries": ["训练负荷"], "events_m": []}}}
        if "claims" in data:
            return {"reviews": [{"claim_key": "a", "status": "supported"}]}
        return {"schema_version": 1, "status": "ok", "data": {"claims": [{
            "claim_key": "a", "text": "本次记录可以说明练习量。",
            "fact_ids": ["F1"] if self.route == "diagnosis" else [], "evidence_ids": ["P1"]}]}}


@pytest.mark.parametrize("question,kind,expected,excluded", [
    ("什么是组间恢复", None, "概念与方法示例", "现成课例示例"),
    ("给一个专项课例", None, "现成课例示例", "概念与方法示例"),
    ("昨天的跑步课如何", "run", "跑步与恢复", "力量与负重"),
    ("昨天的卧推如何", "strength", "力量与负重", "跑步与恢复"),
    ("昨天的技术训练如何", "technique", "技术与体能", "力量与负重"),
    ("昨天的混合训练如何", "mixed", "力量与负重", "技术与体能"),
])
def test_actual_requests(monkeypatch, question, kind, expected, excluded):
    """运行实际业务编排、工具及事实整理。只替换外部模型、数据库访问和任务时钟。"""
    model = Recorder("diagnosis" if kind else "knowledge")
    db = MagicMock()
    monkeypatch.setattr(coach_chat, "configured_chat_model", lambda: model)
    monkeypatch.setattr(coach_chat, "connect", lambda path: nullcontext(db))
    monkeypatch.setattr(coach_chat, "_paused", lambda db: False)
    monkeypatch.setattr(agent_tools, "safety", lambda db: {"epoch": 0, "safety_state": "clear"})
    monkeypatch.setattr(agent_tools, "active_stage", lambda db, lease: stage)
    monkeypatch.setattr(agent_tools, "local_today", lambda db: date(2026, 12, 14))
    monkeypatch.setattr(agent_tools, "candidates", lambda *args: ("请选择", [{"label": "不可外发的候选"}]))
    hits = [dict(id=key, content_hash="h", document_version=1, evidence_status="verified", locator="页面",
                 applicable_events=[], scope="general", heading="标题", title="教材", excerpt=key) for key in ("P1", "P2")]
    monkeypatch.setattr(agent_tools, "search_knowledge", lambda *args, **kwargs: {"data": {"hits": hits}})
    monkeypatch.setattr(agent_tools, "checked_knowledge", lambda db, items, **kwargs: items)
    app = coach_chat.CoachChat(Path("unused"))
    app.skills = SkillCatalog(legacy=False)
    inputs = {"epoch": 0, "text": question, "policy": permission(model, "question")["policy"]}
    tools = agent_tools.AgentTools(app.db_path, ChatLease("test", "t", inputs, {"calls": 0}), lambda: True)
    monkeypatch.setattr(app.jobs, "advance", lambda *args: 30)
    stage = "routing"

    def enter(next_stage):
        """用步骤名模拟已保存的处理进度。"""
        nonlocal stage
        stage = next_stage
        return 30

    result = app._prepare(tools, inputs, {"goal": question, "task_id": "private-id"}, enter, None)(db)
    if kind:
        assert len(model.calls) == 1
        raw = {"kind": "run" if kind == "mixed" else kind}
        if kind in ("strength", "mixed"):
            raw["strength_sets"] = [dict(exercise_key="bench_press", reps_per_set=8,
                                         set_count=3, added_weight_g=20000)]
        row = dict(activity_id="private-id", version=1, source="manual", data_json=json.dumps(raw),
                   local_date="2026-12-13", starts_at=None, duration_ms=None, distance_m=None,
                   supplement_version=None, supplement_json=None, needs_review=0)
        monkeypatch.setattr(agent_tools, "selected_row", lambda *args, **kwargs: row)
        inputs.update(policy=permission(model, "analysis", question)["policy"],
                      search=result["_selection"]["search"], snapshot={"local_date": row["local_date"]})
        tools = agent_tools.AgentTools(app.db_path, ChatLease("selected", "t", inputs, {"calls": 1}), lambda: True)
        result = app._analyze(tools, inputs, {"goal": question}, enter)(db)
    assert result["final_report"]["outcome"] == "answered"
    assert len(model.calls) == 3
    (routing, first), (prompt, answer), (verify, review) = model.calls
    assert "task_id" not in first["todo"] and "task_id" not in answer["todo"]
    assert len(first["skills"]) == 2 and "evidence" not in first and "facts" not in first
    assert expected not in routing and expected in prompt and excluded not in prompt
    assert expected not in verify and "独立核对" in verify
    assert ("同一组合" in verify) == ("课例" in question)
    assert answer["todo"]["goal"] == question and "delete" not in str(answer["todo"])
    required = ["retrieve", "answer", "verify", "publish"]
    assert answer["todo"]["required_steps"] == (["select", "compute"] if kind else []) + required
    assert "## 何时停止" in prompt and "## 完成标准" in prompt
    assert "## 何时停止" not in routing and "## 完成标准" not in verify
    assert "## 执行顺序" not in prompt and "~~~json" not in prompt
    assert [item["evidence_id"] for item in review["evidence"]] == ["P1"]
    assert "suggested_steps" not in review["todo"]
    assert "private-id" not in str(model.calls) and "不可外发的候选" not in str(model.calls)
    if kind:
        assert list(review["facts"]) == list(review["fact_details"]) == ["F1"]
        if kind in ("strength", "mixed"):
            assert any(d["values"].get("added_weight_g") == 20000 for d in answer["fact_details"].values())
        if kind == "mixed":
            assert "跑步与恢复" in prompt
    else:
        assert "facts" not in answer and "fact_details" not in review


@pytest.mark.parametrize("route,expected", [
    ("small_talk", "smalltalk"), ("plan", "plan"), ("activity_query", "activity_query"),
    ("revision", "revision"), ("diagnosis", "clarify"),
])
def test_route_boundaries(route, expected):
    """旧名称只在入口转换。未开放流程和缺少条件的单课不能直接开始回答。"""
    response = {"schema_version": 1, "status": "ok", "data": {"route": route, "safety": "normal"}}
    assert coach_chat._route(response, [])[0] == expected


def test_review_contract():
    """新旧复核格式共用同一套校验。失败状态、冲突编号和不确定判断不能放行。"""
    claims = [{"claim_key": "a"}]
    review = {"reviews": [{"claim_key": "a", "status": "supported"}]}
    wrapped = {"schema_version": 1, "status": "ok", "data": review}
    assert coach_chat._supported(wrapped, claims) == coach_chat._supported(review, claims) == claims
    with pytest.raises(coach_chat.ChatModelError):
        coach_chat._supported({**wrapped, "status": "failed"}, claims)
    review["reviews"].append({"claim_key": "a", "status": "unsupported"})
    assert not coach_chat._supported(wrapped, claims)


def test_version_change_rejects_old_choice():
    """更换提示词版本后旧选课不能接着分析，连活动指标也不取。"""
    app = coach_chat.CoachChat(Path("unused"))
    app.skills = SkillCatalog(legacy=False)
    tools = MagicMock()
    inputs = {"snapshot": {}, "search": {"skill_version": "legacy"}}
    assert app._analyze(tools, inputs, {}, None) is coach_chat._changed
    tools.read.assert_not_called()


def test_prompt_examples_are_valid_json():
    """内置的单行示例必须能解析，避免在少样本提示中教错 JSON 格式。"""
    files = [*ROOT.glob("*/references/*.md"), *ROOT.glob("shared/*.md")]
    samples = [line for path in files for line in path.read_text(encoding="utf-8").splitlines()
               if line.startswith("{")]
    assert len(samples) >= 8
    for sample in samples:
        assert isinstance(json.loads(sample), dict)


def test_wrapped_legacy_review_requires_complete_decisions():
    """缺少外层状态时，旧版逐条判断必须完整且唯一，错误状态和遗漏均不能放行。"""
    claims = [{"claim_key": "a"}, {"claim_key": "b"}]
    reviews = [{"claim_key": "a", "status": "supported"}, {"claim_key": "b", "status": "partial"}]
    wrapped = {"data": {"reviews": reviews}}
    assert coach_chat._supported(wrapped, claims) == claims[:1]
    for invalid in (dict(wrapped, status=None), dict(wrapped, schema_version=2), dict(wrapped, error=True),
                    {"data": {"reviews": reviews[:1]}}, {"data": {"reviews": reviews[:1] * 2}}):
        with pytest.raises(coach_chat.ChatModelError):
            coach_chat._supported(invalid, claims)
