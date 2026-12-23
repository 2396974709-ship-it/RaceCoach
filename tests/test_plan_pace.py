"""验证计时处方、个人历史和高驰区间在本机估距时的优先顺序。"""

from datetime import date, timedelta

import pytest

from racecoach.domain.coros_data import fitness_data
from racecoach.domain.plan_pace import PlanPace
from racecoach.domain.planned_load import running_metrics


def _history(ages, fitness=None):
    """构造当地日期不同的连续跑，每堂两圈，整课配速为300秒/公里。"""
    rows = [dict(id=str(age), date=(date(2030, 1, 1) - timedelta(days=age)).isoformat(),
                 kind="run", distance_m=2000, duration_ms=600000, avg_hr=140,
                 schemes=[dict(laps=[[1, 1000, 300], [2, 1000, 300]])]) for age in ages]
    return PlanPace("2030-01-01", dict(activities=rows, athlete=dict(fitness=fitness)), [], [])


def _block():
    """模型只给工作时间和目标心率，不提供估距结果。"""
    return dict(type="running", duration_s=240, target=dict(unit="bpm", min=135, max=145))


@pytest.mark.parametrize("ages,window", [([0, 1, 13, 14, 27], 14), ([0, 13, 27], 28)])
def test_history_order(ages, window):
    """优先最近两周的三堂；不足才扩大到四周，边界按当地日期计算。"""
    pace = _history(ages)
    b = _block()
    pace.apply(b, "一般耐力")
    assert b["pace_source"].startswith(f"近{window}天3堂")
    assert b["estimated_speed_mps"] == pytest.approx([1000/300]*2)


def test_ineligible_and_zones():
    """重复、待复核、未来、过期和有休息的跑步都不能补足样本。"""
    fitness = fitness_data({"content": [{"type": "text", "text":
        "Recovery zone: 6:00–7:00 /km | Aerobic endurance: 5:00–5:30 /km"}]})
    pace = _history([1, 1, 2, -1, 28, 5, 6, 7], fitness)
    pace.activities[-1]["needs_review"] = True
    pace.activities[-2]["schemes"][0]["laps"][1][1] = 0
    pace.activities[-3]["schemes"][0]["device_phases"] = {"2": "recovery"}
    b = _block()
    pace.apply(b, "一般耐力")
    assert b["pace_source"] == "高驰有氧耐力区"
    assert b["estimated_speed_mps"] == pytest.approx([1000/330, 1000/300])
    b = _block()
    pace.apply(b, "恢复慢跑")
    assert b["pace_source"] == "高驰积极恢复区"


def test_ordinary_without_feedback():
    """未补录用力评分时仅给一般有氧课提供独立连续跑参考，排除多段训练日。"""
    pace = _history([1, 2, 3, 4, 4], {"threshold_pace_ms_per_km": 250000})
    b = _block()
    b["target"] = dict(unit="rpe", min=3, max=4)
    pace.apply(b, "基础有氧")
    assert "3堂连续跑参考" in b["pace_source"]
    assert "未记录用力评分" in b["pace_source"]


def test_threshold_separation():
    """不使用 LT2 配速替代 LT1，也不按主观百分比换算专项速度。"""
    pace = _history([1, 2, 3], {"threshold_pace_ms_per_km": 250000})
    for purpose in ("LT1", "1500米专项耐力", "赛前减量与短专项强度"):
        b = _block()
        pace.apply(b, purpose)
        assert "estimated_speed_mps" not in b
    b = _block()
    pace.apply(b, "LT2")
    assert b["estimated_speed_mps"] == [4, 4]


def test_structured_zone_and_distance():
    """明确标注的秒/公里区间可用。距离课不会附上第二份跑量。"""
    fitness = fitness_data({"structuredContent": {"paceZones": [
        dict(name="LT1", fastestSecondsPerKm=260, slowestSecondsPerKm=280)]}})
    pace = _history([], fitness)
    b = _block()
    pace.apply(b, "LT1")
    assert b["estimated_speed_mps"] == pytest.approx([1000/280, 1000/260])
    fixed = dict(type="running", distance_m=400)
    pace.apply(fixed, "LT1")
    assert fixed == dict(type="running", distance_m=400)


def test_history_dispersion_and_fallback():
    """中间一半区间由每课配速计算，不能取极端值或直接用高驰覆盖个人记录。"""
    pace = _history([1, 2, 3, 4, 5], {"pace_zones": [
        dict(name="有氧耐力区", fastest_ms_per_km=340000, slowest_ms_per_km=360000)]})
    for item, seconds in zip(pace.activities, [240, 280, 300, 315, 360]):
        item["duration_ms"] = seconds * 2000
        item["schemes"][0]["laps"] = [[1, 1000, seconds], [2, 1000, seconds]]
    b = _block()
    pace.apply(b, "一般耐力")
    assert b["estimated_speed_mps"] == pytest.approx([1000/315, 1000/280])
    # 相同目的改强度后必须重新匹配，不能沿用上一堂的结果。
    revised = _block()
    revised["target"].update(min=155, max=160)
    pace.apply(revised, "一般耐力")
    assert revised["pace_source"] == "高驰有氧耐力区"


def test_assessment_work_only():
    """使用已核对的工作段与有依据的训练目的，避免误用含休息的整课平均速度。"""
    pace = _history([1, 2, 3])
    for activity in pace.activities:
        key = activity["id"]
        pace.labels[key] = "LT1 间歇"
        pace.details[key] = dict(segments=[
            dict(role="work", distance_m=1000, seconds=270),
            dict(role="recovery", distance_m=100, seconds=120)])
    b = _block()
    pace.apply(b, "LT1")
    assert b["estimated_speed_mps"] == pytest.approx([1000/270]*2)
    other = _block()
    pace.apply(other, "LT2")
    assert "estimated_speed_mps" not in other


def test_percent_estimates_work_only():
    """自评百分比不同仍沿用同一配速。只累计工作时间，原始目标保持不变。"""
    pace = _history([1, 2, 3], {"threshold_pace_ms_per_km": 250000})
    for low in (60, 70):
        target = dict(unit="percent", min=low, max=low+10, basis="个人自评用力")
        b = dict(_block(), target=target.copy(), sets=1, reps_per_set=2, between_reps=dict(duration_s=120))
        pace.apply(b, "基础有氧耐力")
        assert b["target"] == target
        assert "未按自评百分比换算" in b["pace_source"]
        assert running_metrics(b, "基础有氧耐力")["estimated_m"] == pytest.approx([1600, 1600])


def test_percent_requires_matching_reference():
    """恢复跑、坡跑和专项不能套用普通跑配速。有同目的记录才用历史恢复跑均速。"""
    pace = _history([1, 2, 3], {"threshold_pace_ms_per_km": 250000})
    b = dict(_block(), target=dict(unit="percent", min=50, max=60))
    for purpose in ("辅助恢复跑", "上坡有氧跑", "专项速度", "LT1"):
        pace.apply(b, purpose)
        assert "estimated_speed_mps" not in b
    recovery = _history([1, 2, 24])
    recovery.labels = {a["id"]: "恢复慢跑" for a in recovery.activities}
    recovery.apply(b, "辅助恢复跑")
    assert "近28天3堂" in b["pace_source"]
    assert b["estimated_speed_mps"] == pytest.approx([1000/300]*2)


def test_timed_jog_and_work_are_independent():
    """按实际恢复次数折算区间，不重复加总，重算前清除上版派生值。"""
    from racecoach.domain.running_volume import planned_volume
    from racecoach.application.plan_recheck import _raw_session

    fitness = dict(pace_zones=[dict(name="积极恢复区", fastest_ms_per_km=400000, slowest_ms_per_km=500000)])
    pace = _history([], fitness)
    block = dict(type="running", sets=2, reps_per_set=3, distance_m=400, source_id="B1-D1",
                 between_reps=dict(mode="jog", duration_s=100), between_sets=dict(mode="walk", duration_s=180))
    pace.apply(block, "专项耐力")
    assert block["between_reps"]["estimated_m"] == [200, 250]
    row = dict(kind="training", blocks=[block], warmup_run_m=0, cooldown_run_m=0, evidence_ids=["B1-D1"],
               id="S1", week=1, phase_id="P1")
    total = planned_volume([row], [dict(distance_m=dict(value=2400))])["total"]
    assert total["range_m"] == [3200, 3400]
    assert _raw_session(row, "B1-")["blocks"][0]["between_reps"] == dict(mode="jog", duration_s=100)
    block["between_reps"] = dict(mode="jog", until_hr=120)
    pace.apply(block, "专项耐力")
    assert "estimated_m" not in block["between_reps"]


def test_slow_reference_and_aerobic_alias():
    """缺高驰区间时以本人慢侧样本粗估，专项训练仍不能套用该速度。"""
    pace = _history([1, 2, 3, 4], {"threshold_pace_ms_per_km": 250000})
    for item, seconds in zip(pace.activities, [280, 300, 320, 340]):
        item["duration_ms"] = seconds * 2000
        item["schemes"][0]["laps"] = [[1, 1000, seconds], [2, 1000, seconds]]
    block = dict(_block(), target=dict(unit="percent", min=60, max=70))
    pace.apply(block, "有氧基础")
    assert "连续跑参考" in block["pace_source"]
    recovery = dict(_block(), target=dict(unit="rpe", min=2, max=3))
    pace.apply(recovery, "轻松恢复跑")
    assert "仅粗估" in recovery["pace_source"]
    assert recovery["estimated_speed_mps"] == pytest.approx([1000/340, 1000/325])
