"""验证周负荷目标与日历、项目、依据和个人可用时间之间的约束。"""

from unittest.mock import Mock

import pytest

from racecoach.application.weekly_load import (
    _audit_weeks, _references, _running_reference, _weekly_validator, build_weekly,
)
from racecoach.domain.weekly_load import checked_weekly
from racecoach.domain.plan_outline import InvalidOutline


def _case():
    """同周两个可用日，剩余一个训练日。800 米不能借用 1500 米的 W2。"""
    window = dict(start="2030-01-01", end="2030-01-03", week=1, remaining_days=1,
                  slots={"2030-01-01": [["16:00", "17:00"]], "2030-01-02": [["16:00", "17:00"]]})
    payload = dict(windows=[window], phase={"events_m": [800]}, task={"availability": {"allow_double": False}},
                   sources=[dict(id="W1", excerpt="专项耐力每课工作距离800至1200米")],
                   citations_by_event={"800": ["W1"], "1500": ["W2"]})
    goal = dict(event_m=800, kind="run", purpose="专项耐力", effort="hard", quote="专项耐力每课工作距离800至1200米", unit="m", minimum=800, maximum=1200,
                evidence=dict(kind="range", summary="单课工作米数范围", application="本周一次重点课",
                              per_session=dict(minimum=800, maximum=1200, unit="m")),
                estimate=dict(conditions="已有基础", rationale="按适用范围引入"),
                dates=["2030-01-01"], intensity_basis="同距离实测", recovery="留出恢复日",
                reason="满足引入条件", terms=["专项耐力"], evidence_ids=["W1"])
    segment = dict(week=1, start=window["start"], end=window["end"], progression="首次引入", targets=[goal])
    return dict(status="draft", weeks=[segment], gaps=[]), payload


@pytest.mark.parametrize("changes", [
    {"dates": ["2030-01-03"]}, {"dates": ["2030-01-01", "2030-01-02"]},
    {"dates": ["2030-01-01"] * 2}, {"event_m": 1500}, {"evidence_ids": ["W2"]},
    {"unit": "km"}, {"unit": "qualitative"}, {"unit": "min"}, {"unit": "sessions"},
    {"minimum": 1300}, {"maximum": None}, {"minimum": -1}, {"minimum": True},
    {"terms": []}, {"intensity_basis": " "},
])
def test_reject_bad_target(changes):
    """不允许无效日期、无依据的项目、错误单位或不可能的数量通过。"""
    reply, payload = _case()
    reply["weeks"][0]["targets"][0].update(changes)
    with pytest.raises(InvalidOutline):
        checked_weekly(reply, payload)


def test_distance_and_coverage():
    """总量与工作距离不相容、缺段、重复目标都须退回。"""
    reply, payload = _case()
    week = reply["weeks"][0]
    total = checked_weekly(reply, payload)["weeks"][0]["running_m"]
    assert (total["minimum"], total["maximum"]) == (800, 1200)
    week["running_m"] = dict(minimum=900, maximum=1100, evidence_ids=["W1"], reason="本段合计")
    with pytest.raises(InvalidOutline, match="running_m"):
        checked_weekly(reply, payload)
    del week["running_m"]
    week["targets"] *= 2
    with pytest.raises(InvalidOutline, match="合并"):
        checked_weekly(reply, payload)
    with pytest.raises(InvalidOutline):
        checked_weekly(dict(reply, weeks=[]), payload)


def test_partial_and_qualitative():
    """未知剂量不强制填零，有实质缺口时不可同时提交草稿。"""
    reply, payload = _case()
    reply["weeks"][0]["targets"][0].update(unit="qualitative", minimum=None, maximum=None)
    assert checked_weekly(reply, payload)["status"] == "draft"
    reply.update(status="insufficient", gaps=["缺少引入依据"])
    with pytest.raises(InvalidOutline):
        checked_weekly(reply, payload)
    reply["weeks"] = []
    assert checked_weekly(reply, payload)["gaps"]


def test_fixed_only_and_missing_sources():
    """仅比赛周不调用模型。缺少原文时不生成半份周目标。"""
    prompts, invoke = Mock(), Mock()
    task = {"availability": {"max_days": 1}}
    phase = {"id": "P1", "events_m": [800], "objective": "比赛", "requests": []}
    window = dict(start="2030-01-01", end="2030-01-01", week=1, slots={})
    result = build_weekly(prompts, task, {}, [(phase, window)], [], invoke)
    assert result["weeks"][0]["training_days"] == [] and not prompts.search.called
    window["slots"] = {"2030-01-01": [["10:00", "11:00"]]}
    prompts.search.return_value = {"data": {"hits": []}}
    assert build_weekly(prompts, task, {}, [(phase, window)], [], invoke)["status"] == "insufficient"
    invoke.assert_not_called()


def test_device_only_week_can_continue():
    """没有正式距离时，首次误报缺口可以复核，按日期计算课次，不伪造工作米数。"""
    reply, payload = _case()
    week = dict(estimated_running_m=[48000, 5, 5], estimated_from_coros=5, formal_running_m=[None, 0, 5])
    reference = _running_reference([week])
    assert reference["weeks"][0]["basis"] == "高驰估算" and "热身" in reference["note"]
    validate = _weekly_validator(reference)
    with pytest.raises(InvalidOutline, match="无需补录"):
        validate(dict(status="insufficient", weeks=[], gaps=["没有补录"]), payload)
    goal = reply["weeks"][0]["targets"][0]
    goal.update(unit="sessions")
    del goal["minimum"], goal["maximum"]
    segment = validate(reply, payload)["weeks"][0]
    assert segment["targets"][0]["minimum"] == segment["targets"][0]["maximum"] == 1
    assert "running_m" not in segment


def test_reference_coverage_and_gaps():
    """混合来源不加两遍。未知不当零，真实缺口最多重查一次。"""
    reference = _running_reference([
        dict(estimated_running_m=[15000, 2, 3], estimated_from_coros=1, formal_running_m=[5000, 1, 3]),
        dict(estimated_running_m=[None, 0, 1]), dict(estimated_running_m=[0, 1, 1])])
    mixed, unknown, zero = reference["weeks"]
    assert mixed["meters"] == 15000 and mixed["known"] < mixed["total"]
    assert unknown["meters"] is None and zero["meters"] == 0
    gap = dict(status="insufficient", weeks=[], gaps=["缺少恢复依据"])
    validate = _weekly_validator(reference)
    with pytest.raises(InvalidOutline):
        validate(gap, {})
    assert validate(gap, {}) == gap
    assert _weekly_validator(_running_reference([]))(gap, {}) == gap


def test_four_topics_share_budget():
    """同一片段跨主题只传一次，赛后检索不受赛前阶段过滤。"""
    prompts = Mock()
    prompts.search.side_effect = [
        {"data": {"hits": [{"id": "same"}] + [{"id": f"{i}-{n}"} for n in range(8)]}}
        for i in range(6)]
    phase = dict(events_m=[800], objective="赛前调整", requests=[])
    hits, topics = _references(prompts, phase, None)
    assert len({h["id"] for h in hits}) == len(hits) == 8
    assert len(topics) == 4 and all("W1" in ids and len(ids) >= 2 for ids in topics.values())
    calls = prompts.search.call_args_list
    assert any("赛后恢复" in c.args[0] and c.kwargs["phase"] is None for c in calls)
    assert any("赛前减量" in c.args[0] for c in calls)


def test_multiple_errors_are_actionable():
    """重放历史回复中的零课次、说明超长及缺项层级错误，单次提示一并纠正。"""
    reply, payload = _case()
    segment = reply["weeks"][0]
    segment.update(progression="长" * 301, gaps=["实际缺项"])
    segment["targets"][0].update(unit="sessions", minimum=0, maximum=1)
    with pytest.raises(InvalidOutline) as error:
        checked_weekly(reply, payload)
    assert all(key in str(error.value) for key in ("progression", "gaps", "minimum"))


@pytest.mark.parametrize("changes", [
    {"estimate": None}, {"evidence": {}}, {"minimum": 700},
    {"quote": "不存在的原文"}, {"quote": "专项耐力"}, {"effort": "unknown"},
])
def test_unverified_prescription(changes):
    """禁止以真实编号夹带虚构摘录、总量折扣或无法复算的单课剂量。"""
    reply, payload = _case()
    reply["weeks"][0]["targets"][0].update(changes)
    with pytest.raises(InvalidOutline):
        checked_weekly(reply, payload)


def test_recovery_across_windows():
    """相邻重点日即使来自前一批或固定比赛也要退回，轻松跑可以衔接。"""
    reply, payload = _case()
    payload["previous_targets"] = [dict(targets=[dict(effort="hard", dates=["2029-12-31"])])]
    with pytest.raises(InvalidOutline, match="错开"):
        checked_weekly(reply, payload)
    payload["previous_targets"] = []
    payload["task"]["entries"] = [dict(local_date="2030-01-02")]
    with pytest.raises(InvalidOutline, match="错开"):
        checked_weekly(reply, payload)
    reply["weeks"][0]["targets"][0]["effort"] = "easy"
    assert checked_weekly(reply, payload)["status"] == "draft"


def test_distance_requires_all_runs():
    """两次单课按日期相加，有其他未计距跑时撤销总量。"""
    reply, payload = _case()
    payload["windows"][0]["remaining_days"] = 2
    targets = reply["weeks"][0]["targets"]
    targets[0].update(effort="moderate", dates=list(payload["windows"][0]["slots"]), minimum=1600, maximum=2400)
    assert checked_weekly(reply, payload)["weeks"][0]["running_m"]["minimum"] == 1600
    targets.append(dict(targets[0], purpose="有氧", unit="sessions", minimum=None, maximum=None))
    assert "running_m" not in checked_weekly(reply, payload)["weeks"][0]


def test_passage_selection_and_limit():
    """原文编号必须属于所选来源，截掉“以内”也不能将上限变成规定量。"""
    reply, payload = _case()
    goal = reply["weeks"][0]["targets"][0]
    goal["quote"] = "W1.2"
    original = "专项耐力每课工作距离800至1200米"
    payload["sources"] = [dict(id="W1", passages={"W1.2": original})]
    assert checked_weekly(reply, payload)["weeks"][0]["targets"][0]["quote"] == original
    goal["quote"] = "W2.2"
    with pytest.raises(InvalidOutline):
        checked_weekly(reply, payload)
    goal["quote"] = original
    payload["sources"][0]["passages"]["W1.2"] += "以内"
    with pytest.raises(InvalidOutline):
        checked_weekly(reply, payload)


def test_weekly_streak_includes_fixed_race():
    """跨周连续训练含比赛日，不能因只统计安排的训练日期而漏掉比赛。"""
    weeks = [dict(start="2030-01-01", end="2030-01-06", training_days=[f"2030-01-0{i}" for i in range(1, 7)],
                  segments=[], running_m=None),
             dict(start="2030-01-07", end="2030-01-09", training_days=[], segments=[], running_m=None)]
    _audit_weeks(weeks, {"entries": [{"local_date": "2030-01-07"}]}, _running_reference([]))
    assert weeks[1]["checks"]["longest_streak"] == 7
    assert weeks[1]["checks"]["high_days"] == ["2030-01-07"]


def test_race_name_is_not_a_distance_prescription():
    """项目名称不再误判为工作量，正文陈述留给模型和原文复核。"""
    reply, payload = _case()
    goal = reply["weeks"][0]["targets"][0]
    goal["reason"] = "为800米和次日1500米保留新鲜度"
    assert checked_weekly(reply, payload)["status"] == "draft"
    goal["reason"] = "与5000米节奏课同日合并为一次重点课"
    goal["recovery"] = "休息4分钟"
    assert checked_weekly(reply, payload)["weeks"][0]["running_m"]["minimum"] == 800


def test_source_limits_are_not_targets():
    """只按结构化上限检查工作距离，不从原文里的其他数字推断限额。"""
    from racecoach.domain.weekly_load import source_checks

    target = _case()[0]["weeks"][0]["targets"][0]
    target.update(quote="快速跑200米以下，总距离<1.2公里，强度较大", effort="moderate")
    target["evidence"].update(kind="limit", max_work_m=1200, inclusive=False)
    limits, warnings = source_checks([target])
    assert len(limits) == 1 and limits[0]["meters"] == 1200 and not limits[0]["inclusive"]
    assert not warnings


def test_personal_dose_from_example_and_history():
    """可综合多篇原文调整课例，但必须引用真实历史周和完整原句。"""
    reply, payload = _case()
    payload["weeks"] = [dict(start="2029-12-20", days_recorded=5)]
    payload["sources"] = [dict(id="W1", passages={"W1.1": "每次跑四百米，共跑六次。"}),
                          dict(id="W3", excerpt="比赛前减少总量")]
    payload["citations_by_event"]["800"].append("W3")
    goal = reply["weeks"][0]["targets"][0]
    goal.update(quote="W1.1", evidence_ids=["W1", "W3"], minimum=1600, maximum=1600,
                evidence=dict(kind="example", summary="间歇课例", application="结合减量原则减少趟数"))
    goal["estimate"]["history_start"] = "2029-12-20"
    target = checked_weekly(reply, payload)["weeks"][0]["targets"][0]
    assert target["estimate"]["observed"]["days_recorded"] == 5
    assert target["maximum"] == 1600
    for changes in (dict(estimate=None), dict(estimate=dict(goal["estimate"], history_start="2029-12-21")),
                    dict(evidence_ids=["W1", "W2"]), dict(evidence_ids=["W1", "W1"]),
                    dict(evidence=dict(goal["evidence"], application=" "))):
        reply["weeks"][0]["targets"][0] = dict(goal, **changes)
        with pytest.raises(InvalidOutline):
            checked_weekly(reply, payload)


def test_independent_total_and_estimate():
    """无需确定每日剂量即可给总量范围，原文原则加个人依据可以估计工作范围。"""
    reply, payload = _case()
    week = reply["weeks"][0]
    goal = week["targets"][0]
    payload["sources"][0]["excerpt"] = "维持一般耐力并调整专项比例"
    goal.update(quote="维持一般耐力并调整专项比例", purpose="一般耐力", unit="sessions", minimum=None, maximum=None)
    estimate = dict(conditions="训练基础尚可", rationale="近期转段")
    week["total_goal_m"] = dict(estimate, minimum=5000, maximum=7000, evidence_ids=["W1"])
    result = checked_weekly(reply, payload)["weeks"][0]
    assert result["total_goal_m"]["minimum"] == 5000 and "running_m" not in result
    goal["evidence"] = dict(kind="principle", summary="保持耐力", application="近期转段")
    goal.update(unit="m", estimate=estimate, minimum=3000, maximum=4500)
    assert checked_weekly(reply, payload)["weeks"][0]["running_m"]["minimum"] == 3000
    week["total_goal_m"].update(minimum=1000, maximum=2000)
    with pytest.raises(InvalidOutline, match="总量"):
        checked_weekly(reply, payload)


@pytest.mark.parametrize("changes", [
    {"targets": []}, {"training_days": True}, {"training_days": 3}, {"running_days": 3},
    {"total_goal_m": None}, {"total_goal_m": {"minimum": 3000, "maximum": 2000}},
    {"history_start": "2029-01-01"}, {"evidence_ids": ["V2"]}, {"week": 3}, {"hard_days": 2},
])
def test_independent_overview(changes):
    """高驰估算足以提供规模参考。检查跨周恢复、比赛占位、真实记录和适用项目。"""
    from racecoach.domain.weekly_overview import validate_overview, ordinal

    start = "2029-12-20"
    history = dict(start=start, days_recorded=2, estimated_running_m=[5000, 2, 2], estimated_from_coros=2)
    payload = dict(windows=[dict(week=2, events_m=[800], max_days=2)],
                   running_reference=_running_reference([history]),
                   task=dict(entries=[dict(local_date="2030-01-05")]),
                   sources=[dict(id="V1", allowed_events_m=[800]), dict(id="V2", allowed_events_m=[5000])])
    goal = dict(week=2, training_days=2, running_days=2, strength_days=1, hard_days=1,
                total_goal_m=dict(minimum=4000, maximum=5200), history_start=start,
                evidence_ids=["V1"], synthesis="以恢复原则维持频率", objective="维持", recovery="隔日恢复", uncertainty="设备估算",
                progression="与近期规模相近", volume_change="maintain")
    reply = dict(status="draft", gaps=[], weeks=[goal])
    day = ordinal("2030-01-01")
    calendar = {2: {day, day + 1, day + 3}}
    result, last = validate_overview(reply, payload, calendar, day - 1)
    assert last == day + 1 and result["weeks"][0]["history"]["meters"] == 5000
    goal.update(changes)
    with pytest.raises(InvalidOutline):
        validate_overview(reply, payload, calendar, day - 1)


def test_fixed_overview_without_model():
    """仅比赛的一周无需查询原文或调用模型，比赛距离不混入训练总量。"""
    from racecoach.application.weekly_overview import build_overview

    day = "2030-01-01"
    phase = dict(id="P1", events_m=[800], objective="比赛", load_strategy="恢复")
    batch = dict(week=1, slots={}, start=day, end=day, fixed=[dict(kind="race", date=day)])
    task = dict(entries=[dict(local_date=day)], availability={})
    result = build_overview(None, task, {"weeks": []}, [(phase, batch)], [], None)
    assert result["weeks"][0]["training_days"] == 0
    assert result["weeks"][0]["total_goal_m"] is None


def test_allocation_cannot_rewrite_overview():
    """分配时不能突破整周距离，也不能少排力量日或重新定义整周负荷。"""
    reply, payload = _case()
    goal = dict(week=1, training_days=1, running_days=1, hard_days=1, strength_days=0,
                total_goal_m=dict(minimum=1500, maximum=2000), prior=[], later_days=0)
    payload["overall_goals"] = [goal]
    assert checked_weekly(reply, payload)["status"] == "draft"
    goal["strength_days"] = 1
    with pytest.raises(InvalidOutline, match="分配后剩余"):
        checked_weekly(reply, payload)
    goal["total_goal_m"] = dict(minimum=500, maximum=700)
    with pytest.raises(InvalidOutline, match="整周总跑量"):
        checked_weekly(reply, payload)


def test_purpose_totals_keep_units_and_intensity_separate():
    """跨阶段同目的可以相加，分钟、米、定性目标及不同强度不能混合。"""
    from racecoach.domain.weekly_load import purpose_loads

    reply, _ = _case()
    run = reply["weeks"][0]["targets"][0]
    second = dict(run, dates=["2030-01-04"], evidence_ids=["P2-W1"])
    timed = dict(second, unit="min", minimum=10, maximum=15, effort="easy")
    technique = dict(event_m=800, dates=run["dates"], effort="moderate", kind="technique",
                     unit="qualitative", purpose="跑姿", evidence_ids=["P1-W2"])
    result = purpose_loads([dict(phase_id="P1", targets=[run, technique]),
                            dict(phase_id="P2", targets=[second, timed])])
    distance, skill, minutes = result["by_purpose"]
    assert distance["phases"] == ["P1", "P2"] and distance["minimum"] == 1600
    assert result["known_work_m"] == [1600, 2400] and minutes["maximum"] == 15
    assert "minimum" not in skill and result["unmeasured_runs"][0]["unit"] == "min"
    assert result["effort_dates"] == dict(hard=["2030-01-01", "2030-01-04"], moderate=[], easy=[])


def test_joint_minutes_and_double_sessions():
    """两个计时目的共用时段。禁止两练时不能把两个短时段拼成一堂长课。"""
    reply, payload = _case()
    targets = reply["weeks"][0]["targets"]
    targets[0]["evidence"] = dict(kind="principle", summary="维持耐力", application="合并练习")
    targets[0].update(unit="min", minimum=35, maximum=40, estimate=dict(conditions="有基础", rationale="维持"))
    targets.append(dict(targets[0], purpose="有氧跑", effort="easy"))
    payload["windows"][0]["slots"]["2030-01-01"].append(["19:00", "19:30"])
    with pytest.raises(InvalidOutline, match="可用时间"):
        checked_weekly(reply, payload)
    payload["task"]["availability"]["allow_double"] = True
    assert checked_weekly(reply, payload)["status"] == "draft"


def test_keep_space_for_future_hard_days():
    """下周只有首日可练重点课，本周就不能占用最后一天。转段也要留够重点日。"""
    from racecoach.application.weekly_load import _hard_dates

    calendar = [(None, dict(week=1, slots={"2030-01-06": [], "2030-01-07": []})),
                (None, dict(week=2, slots={"2030-01-08": []}))]
    allowed = _hard_dates(calendar, {}, {1: dict(hard_days=1), 2: dict(hard_days=1)})
    assert allowed[1] == ["2030-01-06"]
    reply, payload = _case()
    payload["windows"][0].update(hard_dates=["2030-01-01"], later_hard_dates=["2030-01-02"])
    payload["overall_goals"] = [dict(week=1, training_days=2, running_days=2, hard_days=2, strength_days=0,
                                     total_goal_m=None, prior=[], later_days=1)]
    with pytest.raises(InvalidOutline, match="后段"):
        checked_weekly(reply, payload)


def test_strength_evidence_for_required_days():
    """有力量日时单独检索对应依据，和其他方向共享八段上限。"""
    prompts = Mock()
    prompts.search.return_value = {"data": {"hits": [dict(id="strength")]}}
    phase = dict(events_m=[800], objective="基础", requests=[])
    hits, topics = _references(prompts, phase, None, strength=True)
    assert len(hits) == 1 and topics["力量训练"] == ["W1"]
    assert any("力量训练" in c.args[0] for c in prompts.search.call_args_list)


def test_same_purpose_separate_days():
    """不同日的同目的练习可有不同剂量，各自校验后合计；同日重复仍拒绝。"""
    reply, payload = _case()
    payload["windows"][0]["remaining_days"] = 2
    targets = reply["weeks"][0]["targets"]
    targets[0]["effort"] = "easy"
    targets.append(dict(targets[0], dates=["2030-01-02"], minimum=900))
    segment = checked_weekly(reply, payload)["weeks"][0]
    assert segment["running_m"]["minimum"] == 1700
    targets[1]["dates"] = targets[0]["dates"]
    with pytest.raises(InvalidOutline, match="同日"):
        checked_weekly(reply, payload)


def test_combined_date_conflicts():
    """模拟多个目标同时错日，固定课次数和合法重点日，不能靠修改剂量凑齐。"""
    from racecoach.domain.weekly_load import date_options, apply_dates

    reply, payload = _case()
    window = payload["windows"][0]
    days = list(window["slots"])
    window.update(remaining_days=2, hard_dates=[days[1]], later_hard_dates=[])
    payload["overall_goals"] = [dict(week=1, training_days=2, running_days=2, hard_days=1,
                                     strength_days=0, total_goal_m=None, prior=[], later_days=0)]
    targets = reply["weeks"][0]["targets"]
    targets.append(dict(targets[0], effort="easy", purpose="一般耐力", dates=[days[1]]))
    options = date_options(reply, payload)
    assert options == [[[days[1]], [days[0]]]]
    assert checked_weekly(apply_dates(reply, {"dates": options[0]}), payload)["status"] == "draft"
    assert targets[0]["dates"] == [days[0]]
    window["hard_dates"] = []
    assert not date_options(reply, payload)


def test_date_search_reserves_previous_hard_day():
    """上一周末是重点日，本周需把两个重点目的展开为三个不相邻的日期。"""
    from racecoach.domain.weekly_load import date_options, apply_dates

    reply, payload = _case()
    window = payload["windows"][0]
    days = [f"2030-01-0{i}" for i in range(1, 8)]
    window.update(end=days[-1], remaining_days=3, hard_dates=days, later_hard_dates=[],
                  slots={day: [["16:00", "18:00"]] for day in days})
    payload["previous_targets"] = [dict(targets=[dict(effort="hard", dates=["2029-12-31"])])]
    payload["overall_goals"] = [dict(week=1, training_days=3, running_days=3, hard_days=3,
                                     strength_days=0, total_goal_m=None, prior=[], later_days=0)]
    week = reply["weeks"][0]
    week["end"] = days[-1]
    goal = week["targets"][0]
    goal["evidence"].pop("per_session")
    week["targets"].append(dict(goal, purpose="专项速度", dates=[days[3]]))
    options = date_options(reply, payload)
    assert options
    for dates in options:
        positions = sorted(days.index(d) for d in set(dates[0] + dates[1]))
        assert len(positions) == 3 and positions[0] > 0
        assert all(b - a >= 2 for a, b in zip(positions, positions[1:]))
        assert checked_weekly(apply_dates(reply, dict(dates=dates)), payload)["status"] == "draft"


def test_dose_and_date_shortfall():
    """两堂课每次1600至2000米，不能为满足三个重点日而突破4000米合计上限。"""
    from racecoach.domain.weekly_load import date_shortfall

    reply, payload = _case()
    goal = reply["weeks"][0]["targets"][0]
    goal.update(minimum=4000, maximum=6000, dates=list(payload["windows"][0]["slots"]))
    goal["evidence"]["per_session"].update(minimum=1600, maximum=2000)
    with pytest.raises(InvalidOutline) as error:
        checked_weekly(reply, payload)
    assert set(error.value.fields) == {("weeks", 0, "targets", 0, "minimum"),
                                       ("weeks", 0, "targets", 0, "maximum"),
                                       ("weeks", 0, "targets", 0, "estimate", "rationale")}
    goal["maximum"] = 4000
    payload["overall_goals"] = [dict(week=6, remaining=dict(hard_days=3), later_days=0)]
    assert "最多支持2天" in date_shortfall(reply, payload)
