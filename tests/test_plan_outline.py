"""回放大纲错引和提前结束，验证字段纠错、赛历与调用预算。"""

from copy import deepcopy
from unittest.mock import Mock

import pytest

from racecoach.adapters.chat_model import ChatModelError
from racecoach.application import plan_preview as preview
from racecoach.domain.plan_outline import InvalidOutline, checked_outline


@pytest.fixture
def case():
    """首赛为长距离，末两天跨项目。原稿提前结束且首段混入中距离资料。"""
    entries = [dict(id=key, event_m=event, local_date=day, days_left=days) for key, event, day, days in (
        ("E1", 5000, "2026-12-27", 7), ("E2", 800, "2027-04-16", 117), ("E3", 1500, "2027-04-17", 118))]
    task = dict(entries=entries, events_m=[5000, 800, 1500], earliest="2026-12-20", last_date="2027-04-17")
    sources = [dict(id=k, applicable_events=events, scope="event", title=k, locator=k, excerpt="阶段依据",
                    allowed_events_m=events) for k, events in (("K1", [800, 1500]), ("K2", [800]), ("K3", [1500]), ("K4", [5000]))]
    common = dict(selection_reason="结合近期训练", duration_reason="按赛历", transition_criteria="完成比赛",
                  load_strategy="调整", activity_ids=[], requests=[])
    rows = [dict(common, id="P1", start="2026-12-20", end="2026-12-27", events_m=[5000],
                 objective="准备首赛", evidence_ids=["K4", "K1"]),
            dict(common, id="P2", start="2026-12-28", end="2027-04-12", events_m=[800, 1500],
                 objective="准备双项", evidence_ids=["K1"])]
    return task, sources, dict(status="draft", phases=rows, gaps=[])


def check(case):
    """只核对大纲，不读取个人档案。"""
    task, sources, draft = case
    return checked_outline(draft, task, dict(key=[]), sources)


def test_collect_independent_errors(case):
    """同一轮指出类型错误、错引、重复编号、漏项、旧天数和越界活动。"""
    first, last = case[2]["phases"]
    first.update(load_strategy=[], activity_ids=["A9"])
    last.update(id="P1", events_m=[800], duration_reason="本阶段共106天")
    with pytest.raises(InvalidOutline) as caught:
        check(case)
    assert set(caught.value.fields) == {("phases", 0, k) for k in
        ("evidence_ids", "load_strategy", "activity_ids")} | {
        ("phases", 1, k) for k in ("events_m", "id", "duration_reason")}


def test_dates_and_queries(case):
    """单侧空日期能推导，冲突不能猜。错误间隔只影响查询时保留其余线索。"""
    first, last = case[2]["phases"]
    first.update(evidence_ids=["K4"], requests=[
        dict(event_m=5000, terms=["接续"], question="在5000米比赛周内是否应为10日后接续的800米保留速度？"),
        None, dict(event_m=5000, terms=["赛前"], question="如何减量？")])
    del first["end"]
    rows = check(case)["phases"]
    assert rows[0]["end"] == "2026-12-27" and len(rows[0]["requests"]) == 1
    first["end"] = last["start"]
    with pytest.raises(InvalidOutline) as caught:
        check(case)
    assert set(caught.value.fields) == {("phases", 0, "end"), ("phases", 1, "start")}


@pytest.fixture
def run(case, tmp_path, monkeypatch):
    """只替换数据库、检索和模型，走真实提示词、校验及合并流程。"""
    task, sources, draft = case
    data = dict(athlete={}, weeks=[], activities=[])
    monkeypatch.setattr(preview, "read_plan_inputs", Mock(return_value=dict(task=task, data=data, fingerprint="v")))
    monkeypatch.setattr(preview, "_select_sources", Mock(return_value=[]))
    monkeypatch.setattr(preview, "_knowledge", Mock(return_value=sources))
    monkeypatch.setattr(preview, "_sources", Mock())
    monkeypatch.setattr("racecoach.application.training_plan._sources", Mock(return_value=sources))

    def generate(*answers, daily=False):
        """逐次取预设回复，多调用一次即测试失败。"""
        model = Mock()
        model.complete.side_effect = [dict(ids=[]), *answers]
        result = preview.preview(tmp_path, model, daily=daily)
        return result, model.complete.call_args_list
    return generate


def test_replay_calendar_before_repair(case, run):
    """原稿两处错误只需修引用。即使首次回复损坏，剩余两次也足够。"""
    raw = case[2]
    raw["phases"][-1]["duration_reason"] = "本段约三周，参考赛前10天的资料"
    before = deepcopy(raw)
    result, calls = run(ChatModelError("模型未返回有效结果。"), raw, dict(corrections={"F1": ["K4"]}))
    patch = calls[-1].args[1]
    assert patch["repair"]["F1"]["path"] == ["phases", 0, "evidence_ids"]
    assert len(calls) == 4 and raw == before
    last = result["outline"]["phases"][-1]
    assert last["end"] == "2027-04-17"
    assert last["duration_reason"] == "本段共111天，参考赛前10天的资料"


def test_repair_project_and_refs(case, run):
    """错误项目不能使候选引用只剩已结束项目。"""
    first, last = case[2]["phases"]
    first["evidence_ids"] = ["K4"]
    last.update(events_m=[5000], evidence_ids=["K4"])
    result, calls = run(case[2], dict(corrections={"F1": [800, 1500], "F2": ["K1"]}))
    patch = calls[-1].args[1]
    assert patch["affected_rows"]["phases.1"]["end"] == "2027-04-17"
    assert patch["repair"]["F2"]["expected"]["allowed"] == ["K1", "K2", "K3"]
    assert result["outline"]["status"] == "draft"


def test_real_gap_and_repeated_error(case, run):
    """无补录也允许重新判断阶段。明确报缺时不进入周规划，同字段不无限重试。"""
    gap = dict(status="insufficient", gaps=["缺阶段资料"])
    result, calls = run(gap, case[2], dict(gaps=["缺双项资料"]), daily=True)
    assert len(calls) == 4 and result["schedule"]["gaps"] == ["缺双项资料"]
    with pytest.raises(InvalidOutline):
        run(case[2], dict(corrections={"F1": ["K1"]}))


def test_reserved_calls_and_time():
    """可选阶段不能花掉最后三次或最后75秒，大纲仍受全局限制。"""
    for stage in ("select", "recent", "assess"):
        with pytest.raises(preview.PreparationLimit):
            preview._remaining(stage, 5, 8, 600)
        with pytest.raises(preview.PreparationLimit):
            preview._remaining(stage, 4, 8, 75)
        assert preview._remaining(stage, 4, 8, 76) == 1
    assert preview._remaining("outline", 7, 8, 10) == 10
    with pytest.raises(ChatModelError):
        preview._remaining("outline", 8, 8, 10)


def test_only_search_missing_event(case, monkeypatch):
    """只为缺资料的项目再检索一次，不重复搜索已经覆盖的项目。"""
    task, sources, _ = case
    search = Mock(side_effect=[[sources[0]], [sources[-1]]])
    monkeypatch.setattr(preview, "_select_sources", search)
    hits = preview._knowledge(None, task, [])
    assert {h["id"] for h in hits} == {"K1", "K4"}
    assert search.call_count == 2 and search.call_args.args[1][0][1] == [5000]


def test_safety_and_transport_are_not_retried(run):
    """服务和安全异常不能通过省略分析或重复调用绕过。"""
    with pytest.raises(ChatModelError, match="网络"):
        run(ChatModelError("网络异常"))
    with pytest.raises(ValueError, match="安全"):
        run(dict(needs_safety_review=True))
