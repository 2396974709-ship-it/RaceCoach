"""训练量审查中的反例。全部使用模拟数据，不调用云端或读取个人库。"""

import pytest

from racecoach.application.daily_schedule import _validate
from racecoach.application.plan_review import validate_review
from racecoach.application.weekly_load import _running_reference
from racecoach.domain.plan_outline import InvalidOutline
from racecoach.domain.weekly_load import checked_weekly
from racecoach.domain.weekly_overview import validate_overview
from test_daily_schedule import _allocated, _draft
from test_weekly_load import _case


def test_baseline_direction():
    """四万米变成十二万米不能称为维持，方向正确时仍应保留变化幅度供复核。"""
    start = "2029-12-20"
    history = dict(start=start, days_recorded=4, estimated_running_m=[40000, 4, 4], estimated_from_coros=4)
    payload = dict(windows=[dict(week=1, events_m=[800], max_days=4)],
                   running_reference=_running_reference([history]), task=dict(entries=[]),
                   sources=[dict(id="V1", allowed_events_m=[800])])
    goal = dict(week=1, training_days=4, running_days=4, hard_days=1, strength_days=0,
                total_goal_m=dict(minimum=120000, maximum=130000), history_start=start, synthesis="稳定为主", objective="训练",
                progression="维持", volume_change="maintain", recovery="恢复", uncertainty="估算", evidence_ids=["V1"])
    reply = dict(status="draft", gaps=[], weeks=[goal])
    with pytest.raises(InvalidOutline, match="方向"):
        validate_overview(reply, payload, {1: {1, 2, 3, 4}}, None)
    goal.update(volume_change="increase", progression="增加")
    result, _ = validate_overview(reply, payload, {1: {1, 2, 3, 4}}, None)
    assert result["weeks"][0]["comparison"]["change_percent"] == [200, 225]


@pytest.mark.parametrize("quote", ["专项耐力训练", "W1.1", "W1.2"])
def test_no_truncation_or_generic_estimate(quote):
    """不能省略上限，也不能换成空泛原则后随意开量。"""
    reply, payload = _case()
    payload["sources"][0]["passages"] = {"W1.1": "专项耐力训练总工作距离不超过1200米。", "W1.2": "训练要循序渐进。"}
    payload["overall_goals"] = [dict(week=1, training_days=1, running_days=1, hard_days=1,
                                     strength_days=0, prior=[], later_days=0, total_goal_m=None)]
    goal = reply["weeks"][0]["targets"][0]
    goal["evidence"] = dict(kind="principle", summary="循序渐进", application=" ")
    if quote != "W1.2":
        goal["evidence"].update(kind="limit", max_work_m=1200, inclusive=True, application="遵守上限")
    goal.update(quote=quote, minimum=8000, maximum=9000,
                                          estimate=dict(conditions="正常", rationale="维持"))
    with pytest.raises(InvalidOutline):
        checked_weekly(reply, payload)


def test_same_day_hard_purposes():
    """同一天有多个重点目的只算一天。"""
    reply, payload = _case()
    targets = reply["weeks"][0]["targets"]
    targets.append(dict(targets[0], purpose="力量", kind="strength", unit="sessions", minimum=None, maximum=None))
    assert checked_weekly(reply, payload)["status"] == "draft"


@pytest.mark.parametrize("case", ["rpe", "percent", "jog", "weight", "limit", "reps"])
def test_reject_unjustified_dose(case):
    """即使已排总米数正确，也须核对强度、组间恢复、同动作重量、原文上限和趟数。"""
    row, data = _allocated()
    block = row["blocks"][0]
    goal = data["weekly_target"]["targets"][0]
    if case == "rpe":
        row["high_intensity"] = False
        goal["effort"] = "easy"
        block["target"] = dict(min=10, max=10, unit="rpe", basis="自评")
    elif case == "percent":
        block["target"] = dict(min=450, max=450, unit="percent", basis="自评")
    elif case == "jog":
        block["between_reps"]["duration_s"] = 1
    elif case == "weight":
        data["athlete"]["references"] = [dict(type="strength_1rm", exercise_key="bench_press", weight_g=100000)]
        row["blocks"].append(dict(type="strength", evidence=goal["evidence"], exercise="bench_press", weight_kg=500,
                                  sets=1, amount=5, unit="reps", intensity="适中", goal_id="T2", source_id="D1"))
        data["weekly_target"]["targets"].append(dict(goal, goal_id="T2", kind="strength", purpose="力量",
                                                      unit="sets", minimum=1, maximum=1))
    elif case == "limit":
        block["evidence"].update(max_work_m=1200, inclusive=True)
        data["sources"][0]["excerpt"] += "，总工作距离不超过1200米。"
    else:
        del block["example"]
    with pytest.raises(InvalidOutline):
        _validate(_draft([row]), data)


@pytest.mark.parametrize("refs", [[], ["A"], ["B"], ["A", "X"], ["A", "B"]])
def test_independent_review_coverage(refs):
    """复核必须查原文和新证据，不能遗漏对象或用错误编号。"""
    payload = dict(checks=[dict(target="W1", events_m=[800], original_ids=["A"], independent_ids=["B"])],
                   sources=[dict(id=key, scope="general") for key in ("A", "B")])
    reply = dict(status="pass", issues=[], checks_done=[dict(target="W1", source_check="核对原文", reason="已对比", evidence_ids=refs)])
    if refs == ["A", "B"]:
        assert validate_review(reply, payload)["status"] == "pass"
    else:
        with pytest.raises(InvalidOutline):
            validate_review(reply, payload)


@pytest.mark.parametrize("text,sets", [("间歇跑400米×6", 1), ("间歇跑，每次跑400米，共跑六次。", 1),
                                        ("间歇跑，分两组，每组跑3趟400米。", 2)])
def test_example_direction(text, sets):
    """模拟模型读懂等价写法。原例和个体调整分开复算，原例不替代本人目标。"""
    row, data = _allocated()
    data["sources"][0]["excerpt"] = text
    block = row["blocks"][0]
    block.update(example=dict(sets=sets, reps_per_set=6 // sets, distance_m=400))
    block["evidence"]["application"] = "转段后缩短每趟，保留趟数"
    result = _validate(_draft([row]), data)
    comparison = result["sessions"][0]["blocks"][0]["comparison"]
    assert comparison == dict(original=dict(reps=6, distance_m=2400), planned=dict(reps=6, distance_m=1800))
    assert any("调整" in flag for flag in result["checks"]["review"])


def test_principle_requires_personal_reason():
    """只有原则时不伪造原例，缺少个人依据则拒绝。"""
    row, data = _allocated()
    block = row["blocks"][0]
    del block["example"]
    data["sources"][0]["excerpt"] = "专项耐力训练应逐步引入"
    block["evidence"] = dict(kind="principle", summary="逐步引入", application="近期完成同类练习，维持趟数")
    assert _validate(_draft([row]), data)["checks"]["total_status"] == "within"
    block["evidence"]["application"] = ""
    with pytest.raises(InvalidOutline):
        _validate(_draft([row]), data)


def test_review_requires_source_check():
    """仅回传编号和一句结论，不能冒充已检查原文。"""
    payload = dict(checks=[dict(target="W1", events_m=[800], original_ids=["A"], independent_ids=["A"])],
                   sources=[dict(id="A", scope="general")])
    reply = dict(status="pass", issues=[], checks_done=[dict(target="W1", reason="通过", evidence_ids=["A"])])
    with pytest.raises(InvalidOutline, match="source_check"):
        validate_review(reply, payload)


def test_session_range_is_not_a_weekly_total():
    """即使整周能容纳该课，也不许突破当前资料明确的单课范围。"""
    row, data = _allocated()
    row["blocks"][0]["evidence"].update(per_session=dict(unit="m", minimum=1200, maximum=1600))
    with pytest.raises(InvalidOutline, match="单课"):
        _validate(_draft([row]), data)


def test_review_cannot_skip_an_item():
    """即使复核模型给了通过，漏掉一个检查对象也拦截。"""
    checks = [dict(target=t, original_ids=["A"], independent_ids=["B"], events_m=[800]) for t in ("S1", "S2")]
    reply = dict(status="pass", issues=[], checks_done=[dict(target="S1", source_check="核对原文", reason="依据", evidence_ids=["A", "B"])])
    with pytest.raises(InvalidOutline, match="逐项"):
        validate_review(reply, dict(checks=checks, sources=[dict(id=k, scope="general") for k in ("A", "B")]))


def test_date_repair_keeps_evidence_and_amount():
    """旧稿多排一天时，候选仅调整日期，不能改组次或跳过资料验证。"""
    from racecoach.domain.weekly_load import DateConflict, apply_dates, date_options

    draft, payload = _case()
    goal = draft["weeks"][0]["targets"][0]
    goal["dates"].append("2030-01-02")
    goal["evidence"].pop("per_session")
    payload["overall_goals"] = [dict(week=1, training_days=1, running_days=1, hard_days=1,
                                     strength_days=0, prior=[], later_days=0, total_goal_m=None)]
    with pytest.raises(DateConflict):
        checked_weekly(draft, payload)
    choices = date_options(draft, payload)
    assert len(choices) == 2
    for dates in choices:
        updated = apply_dates(draft, dict(dates=dates))
        assert updated["weeks"][0]["targets"][0] == dict(goal, dates=dates[0])
        assert checked_weekly(updated, payload)["status"] == "draft"
    with pytest.raises(InvalidOutline):
        apply_dates(draft, dict(dates=choices[0], minimum=10))


def test_review_must_cover_every_block():
    """复核不能只评价主项遗漏副项。"""
    payload = dict(checks=[dict(target="S1", events_m=[800, 1500], original_ids=["A"], independent_ids=["A"],
                                data=dict(session=dict(blocks=[{}, {}])))], sources=[dict(id="A", scope="general")])
    item = dict(target="S1", reason="检查", source_check="原文", block_checks=["主项"], evidence_ids=["A"])
    reply = dict(status="pass", issues=[], checks_done=[item])
    with pytest.raises(InvalidOutline, match="block_checks"):
        validate_review(reply, payload)
    item["block_checks"].append("副项")
    assert validate_review(reply, payload)["status"] == "pass"


def test_review_requires_reason_for_nonoverlapping_increase():
    """即便低于历史中位数，本周下限超过前周上限也须说明恢复与加量条件。"""
    item = dict(target="W3", original_ids=["A"], independent_ids=["B"], events_m=[800],
                data=dict(goal=dict(changes=dict(minimum_increase_m=10000, vs_median_pct=-26))))
    payload = dict(checks=[item], sources=[dict(id=k, scope="general") for k in ("A", "B")])
    finding = dict(target="W3", source_check="已对照", reason="低于历史中位数", evidence_ids=["A", "B"])
    reply = dict(status="pass", issues=[], checks_done=[finding])
    with pytest.raises(InvalidOutline) as issue:
        validate_review(reply, payload)
    assert ("checks_done", 0, "transition_check") in issue.value.fields
    finding["transition_check"] = "前周为比赛减量周，恢复后才按历史可承受范围逐步回升"
    assert validate_review(reply, payload)["status"] == "pass"
