"""回归真实排课中出现的漏检、跨阶段天数冲突和周跑量缺口。"""

from unittest.mock import Mock

import pytest

from racecoach.application.daily_schedule import _references
from racecoach.application.plan_reconcile import _candidates
from racecoach.domain.plan_outline import InvalidOutline
from racecoach.domain.weekly_load import checked_weekly, remaining_goal
from test_weekly_load import _case


def test_primary_even_when_mixed_results_are_sparse():
    """组合检索只有三条无关资料时，仍要独立检索一般耐力。"""
    def search(terms, events, **kwargs):
        """仅独立检索能命中，且不能引用其他项目的课例。"""
        hits = [dict(id=i, scope="general", excerpt="赛前减量") for i in range(3)]
        if terms == ["一般耐力"]:
            hits = [dict(id=4, scope="event", applicable_events=[800], excerpt="一般耐力"),
                    dict(id=5, scope="general", excerpt="持续跑训练方法")]
        return {"data": {"hits": hits}}

    goal = dict(purpose="一般耐力", terms=["持续跑", "有氧跑", "赛前减量"], event_m=5000)
    hits = _references(Mock(search=search), dict(events_m=[5000], objective="赛前"), dict(targets=[goal]))
    assert [hits[int(k[1:])-1]["id"] for k in goal["source_ids"]] == [5]


@pytest.mark.parametrize("hard_days", [1, 2])
def test_shared_strength_day_leaves_five_days_but_four_runs(hard_days):
    """首段力量和跑步重合，末段只有跑步。原周数不可能同时满足。"""
    draft, payload = _case()
    window = payload["windows"][0]
    days = [f"2030-01-0{i}" for i in range(1, 6)]
    window.update(slots={d: [["16:00", "17:00"]] for d in days}, end=days[-1], remaining_days=5)
    week = draft["weeks"][0]
    week["end"] = days[-1]
    run = week["targets"][0]
    week["targets"].append(dict(run, dates=days[1:], purpose="恢复跑", effort="easy",
                                minimum=3200, maximum=4800))
    prior = [dict(kind=k, event_m=5000, purpose="前段", dates=["2029-12-30"], effort="easy",
                  unit="sessions") for k in ("run", "strength")]
    goal = dict(week=1, training_days=6, running_days=5, strength_days=1, hard_days=hard_days,
                prior=prior, later_days=0, max_days=6, total_goal_m=None)
    goal["remaining"] = remaining_goal(goal, prior)
    payload["overall_goals"] = [goal]
    _, options = _candidates(draft, payload)
    assert options and all(o["training_days"] == o["running_days"] for o in options)
    assert all(o["hard_days"] == 1 and o["strength_days"] == 1 for o in options)
    assert goal["running_days"] == 5


def test_week_distance_gap_and_cross_phase_reserve():
    """工作跑最多22.2公里，附加跑量不足时拒绝45公里的周下限，不能重复累计前段。"""
    draft, payload = _case()
    run = draft["weeks"][0]["targets"][0]
    run.update(minimum=15000, maximum=22200)
    run["evidence"]["per_session"] = None
    goal = dict(week=1, training_days=1, running_days=1, hard_days=1, strength_days=0,
                prior=[], later_days=0, total_goal_m=dict(minimum=45000, maximum=55000), prior_m=[0, 0])
    payload["overall_goals"] = [goal]
    extras = dict(warmup_m=2000, cooldown_m=1000, recovery_m=500, other_work_m=0, basis="依据近期记录")
    draft["weeks"][0]["distance_plan"] = extras
    with pytest.raises(InvalidOutline, match="45000"):
        checked_weekly(draft, payload)
    goal["prior_m"] = [20000, 20000]
    checked_weekly(draft, payload)
    extras["other_work_m"] = 1000
    with pytest.raises(InvalidOutline):
        checked_weekly(draft, payload)


def test_per_day_patch_preserves_other_runs():
    """按明确单日单位乘以日期数。恢复跑、周目标和附加距离不可被更改。"""
    from racecoach.application.plan_repair import FieldRepair
    from racecoach.domain.weekly_load import MileageConflict

    draft, payload = _case()
    week = draft["weeks"][0]
    run = week["targets"][0]
    run.update(effort="easy", purpose="一般耐力", minimum=7000, maximum=9000,
               dates=["2030-01-01", "2030-01-02"])
    run["evidence"]["per_session"] = None
    week["targets"].insert(0, dict(run, purpose="恢复跑", minimum=1000, maximum=2000))
    week["distance_plan"] = dict(warmup_m=0, cooldown_m=0, recovery_m=0, other_work_m=0, basis="测试")
    payload["windows"][0]["remaining_days"] = 2
    payload["overall_goals"] = [dict(week=1, training_days=2, running_days=2, hard_days=0, strength_days=0,
                                     prior=[], later_days=0, total_goal_m=dict(minimum=17000, maximum=20000), prior_m=[0, 0])]
    with pytest.raises(MileageConflict) as error:
        checked_weekly(draft, payload)
    repair = FieldRepair(draft, error.value)
    reply = dict(per_day_min_m=8000, per_day_max_m=9000, estimate=run["estimate"])
    # 个人依据支持的整段量偏低时，只复核原方案，不能强行补量或接受格式错误。
    assert repair.conflicts_with_week(dict(reply, per_day_min_m=3000, per_day_max_m=4000))
    assert not repair.conflicts_with_week(reply)
    assert not repair.conflicts_with_week(dict(reply, per_day_min_m=False))
    fixed = repair.apply(reply)
    assert fixed["weeks"][0]["targets"][0] == week["targets"][0]
    assert checked_weekly(fixed, payload)["weeks"][0]["planned_m"] == [17000, 20000]
    for bad in (False, 0, 2000, 24000, float("nan")):
        with pytest.raises(InvalidOutline):
            repair.apply(dict(reply, per_day_min_m=bad))
    assert run["minimum"] == 7000


def test_cited_cap_and_nested_empty_gaps():
    """同一原文既给课例也给上限。空清单可移回顶层，真实缺口、违规引用和超量必须拒绝。"""
    from racecoach.domain.plan_numbers import normalize_allocation

    draft, payload = _case()
    week = draft["weeks"][0]
    week["gaps"] = draft.pop("gaps")
    run = week["targets"][0]
    payload["sources"].append(dict(id="W3", passages={"W3.1": "工作量控制在2公里以内，例如6个300米"}))
    payload["citations_by_event"]["800"].append("W3")
    run.update(quote="W3.1", evidence_ids=["W1", "W3"], minimum=3500, maximum=4500,
               evidence=dict(kind="example", summary="总量约2公里内", application="参考课例"))
    with pytest.raises(InvalidOutline, match="不超过2000"):
        checked_weekly(normalize_allocation(draft, payload), payload)
    run.update(minimum=1600, maximum=1800)
    result = checked_weekly(normalize_allocation(draft, payload), payload)
    assert result["weeks"][0]["targets"][0]["evidence_ids"] == ["W3", "W1"]
    week["gaps"] = ["依据不够"]
    with pytest.raises(InvalidOutline):
        checked_weekly(normalize_allocation(draft, payload), payload)
    week["gaps"] = []
    run["evidence_ids"].append("W2")
    with pytest.raises(InvalidOutline):
        checked_weekly(normalize_allocation(draft, payload), payload)
