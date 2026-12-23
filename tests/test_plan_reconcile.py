"""验证跨阶段只修改冲突周，不能绕过日期、剂量和资料限制。"""

from copy import deepcopy
from unittest.mock import Mock

import pytest

from racecoach.application.plan_reconcile import reconcile_week
from racecoach.domain.weekly_load import checked_weekly, DateConflict, date_shortfall, remaining_goal
from test_weekly_load import _case


def _conflict():
    """同一周前段已排轻松跑，后段的剂量只支持一次重点训练，原计划要求两次。"""
    draft, payload = _case()
    window = payload["windows"][0]
    window["slots"]["2030-01-03"] = [["16:00", "17:00"]]
    prior = [dict(event_m=800, purpose="轻松跑", kind="run", dates=["2029-12-30"], effort="easy", unit="m", minimum=2000)]
    goal = dict(week=1, training_days=2, running_days=2, hard_days=2, strength_days=0,
                total_goal_m=dict(minimum=5000, maximum=6000), history_start=None, max_days=3,
                objective="保持耐力", recovery="休息", progression="维持", uncertainty="估算",
                synthesis="依据原文", events_m=[800], evidence_ids=["week1-V3"])
    payload["task"].update(entries=[], events_m=[800])
    payload.update(overall_goals=[dict(goal, prior=prior, later_days=0, remaining=remaining_goal(goal, prior))],
                   running_reference=dict(weeks=[]))
    with pytest.raises(DateConflict):
        checked_weekly(draft, payload)
    issue = dict(draft=draft, conflict=date_shortfall(draft, payload), notes=["估算"], shared=[])
    assert issue["conflict"]
    return issue, payload, {1: goal, 2: dict(goal, week=2)}


def _run(case, changes):
    """模拟模型选择和原文授权结果，保留真实的日历搜索和两层校验。"""
    issue, payload, goals = case
    prompts = Mock()
    prompts.prepare.return_value = ("复核", dict(task=payload["task"], running_reference=payload["running_reference"],
                                               sources=[dict(id="V1", allowed_events_m=[800])]))

    def invoke(request, validate):
        """只回答当前周，不重写原始目标。"""
        reply = dict(option=1, evidence_ids=["V1"], synthesis="保留总量", recovery="隔日", progression="稳定")
        return validate({**reply, **changes}, request[1])

    return reconcile_week(issue, payload, prompts, goals, [dict(id="week1-V3", chunk_id=9)],
                          [[dict(id=9)]], [(None, payload["windows"][0])], invoke)


def test_reconcile_preserves_prior_and_mileage():
    """原周目标、下一周、前段和草稿不变，返回的修订可定位到原周引用。"""
    case = _conflict()
    case[1]["task"]["entries"] = [dict(local_date="2029-12-31")]
    before = deepcopy(case)
    result = _run(case, {})
    assert case == before
    assert result["status"] == "draft"
    revised = result["revision"]
    assert revised["hard_days"] == 1 and revised["adjustment"]["previous_hard_days"] == 2
    assert revised["total_goal_m"] == case[2][1]["total_goal_m"]
    assert revised["evidence_ids"] == ["week1-V3"]
    assert result["weeks"][0]["uncertainty_notes"] == ["估算"]
    target = result["weeks"][0]["targets"][0]
    assert target["dates"][0] != "2030-01-01" and target["maximum"] == 1200


@pytest.mark.parametrize("changes", [{"option": True}, {"option": 99}, {"evidence_ids": ["V9"]},
                                     {"hard_days": 0}, {"gaps": ["依据不足"]}, {"recovery": ""}])
def test_reject_unsafe_revision(changes):
    """错误引用、越权、无依据或不合法的方案均不提交。"""
    case = _conflict()
    before = deepcopy(case)
    result = _run(case, changes)
    assert result["status"] == "insufficient" and result["weeks"] == []
    assert case == before


def test_no_second_rollback_or_race_override():
    """同周只复核一次，比赛前后无可用日期也不能放宽限制。"""
    case = _conflict()
    case[2][1]["adjustment"] = {}
    assert "已经复核" in _run(case, {})["gaps"][0]
    del case[2][1]["adjustment"]
    case[1]["task"]["entries"] = [dict(local_date="2030-01-02")]
    assert "可行方案" in _run(case, {})["gaps"][0]


def test_volume_revision_is_derived_and_cannot_be_overwritten():
    """低于原周下限时只接受复算后的唯一范围，模型不能重填新的跑量。"""
    case = _conflict()
    issue, payload, goals = case
    current = payload["overall_goals"][0]
    current.update(hard_days=1, prior_m=[2000, 2000])
    goals[1]["hard_days"] = 1
    current["remaining"] = remaining_goal(current, current["prior"])
    issue["draft"]["weeks"][0]["distance_plan"] = dict(warmup_m=500, cooldown_m=300, recovery_m=0,
                                                        other_work_m=0, basis="沿用本人距离")
    from racecoach.domain.weekly_load import VolumeConflict
    with pytest.raises(VolumeConflict) as error:
        checked_weekly(issue["draft"], payload)
    issue.update(conflict=str(error.value), volume=error.value.volume)
    result = _run(case, {})
    assert result["revision"]["total_goal_m"] == dict(minimum=3600, maximum=4000)
    assert result["revision"]["adjustment"]["previous_total_goal_m"] == goals[1]["total_goal_m"]
    assert _run(case, dict(total_goal_m={"maximum": 100000}))["status"] == "insufficient"


def test_combined_day_and_mileage_conflict():
    """天数和总量同时冲突也只复核一次，模型不能替换程序复算的米数。"""
    case = _conflict()
    issue, payload, goals = case
    payload["overall_goals"][0]["prior_m"] = [2000, 2000]
    issue["draft"]["weeks"][0]["distance_plan"] = dict(warmup_m=500, cooldown_m=300, recovery_m=0,
                                                        other_work_m=0, basis="延续原有距离")
    revision = _run(case, {})["revision"]
    assert revision["hard_days"] == 1
    assert revision["total_goal_m"] == dict(minimum=3600, maximum=4000)
    assert goals[1]["hard_days"] == 2 and goals[1]["total_goal_m"]["minimum"] == 5000


def test_current_dates_are_computed():
    """调整明细来自正式日期，禁止模型同时给出第二份逐日安排。"""
    case = _conflict()
    result = _run(case, {})
    days = result["revision"]["adjustment"]["assignments"]
    actual = {day for t in result["weeks"][0]["targets"] for day in t["dates"]}
    assert set(days) == actual | {"2029-12-30"}
    from racecoach.domain.plan_outline import InvalidOutline
    with pytest.raises(InvalidOutline) as error:
        _run(case, {"progression": "12月30日另做力量"})
    assert set(error.value.fields) == {("progression",)}
