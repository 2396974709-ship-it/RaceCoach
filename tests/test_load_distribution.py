"""核对多维负荷的计量、缺项、跨日衔接及模型推断隔离。"""

import json
from datetime import date

import pytest

from racecoach.domain.training_load import summarize_load, load_record
from racecoach.domain.planned_load import planned_weeks, assessed_load
from racecoach.domain.plan_outline import checked_assessment
from racecoach.storage.plan_inputs import _history
from racecoach.storage.training_load import coverage_complete


def _row(day, key, groups=(), start=None, end=None, **details):
    """模拟经可见性和版本筛选的一堂手动训练。"""
    data = {"kind": "run", "sprint_groups": groups, **details}
    return dict(activity_id=key, version=1, local_date=day, starts_at=start, ends_at=end,
                data_json=json.dumps(data), source="manual", supplement_version=None, needs_review=False,
                distance_m=5000, duration_ms=None, supplement_json=None)


def _group(purpose="event_speed", intensity="all_out"):
    """构造三趟、两次恢复的训练组，未记录每趟用时。"""
    return dict(purpose=purpose, actual_intensity=intensity, reps=3, distance_m_per_rep=150, recovery_ms=120000)


def test_mixed_load():
    """同一目的的不同强度只计一堂，正式总量不再加分段，缺用时不能报零。"""
    row = _row("2026-01-01", "a", [_group(), _group(intensity=85), _group("acceleration")],
               strength_goal="power", strength_sets=[{"exercise_key": "squat", "set_count": 3, "reps_per_set": 5}])
    report = summarize_load([row])
    speed, acceleration, strength = report["purposes"]
    assert speed["session_count"] == 1 and speed["reps"] == 6
    assert speed["distance_m"]["value"] == 900 and speed["duration_ms"]["value"] is None
    assert speed["recovery_ms"]["value"] == 480000
    assert acceleration["distance_m"]["value"] == 450 and strength["purpose"] == "power"
    assert report["formal_running_m"]["value"] == 5000
    assert report["distribution"]["high_sessions"] == ["a"]


def test_cross_week():
    """跨周按真实时区算课间隔，首日两练不重复计算连续天数。"""
    before = _row("2026-01-04", "a", [_group()], "2026-01-04T19:00:00+08:00", "2026-01-04T12:00:00Z")
    first = _row("2026-01-05", "b", [_group()], "2026-01-05T07:00:00+08:00", "2026-01-05T08:00:00+08:00")
    second = _row("2026-01-05", "c", [], "2026-01-05T08:00:00+08:00")
    previous = load_record(summarize_load([before])["sessions"][0])
    report = summarize_load([second, first], previous=[previous])
    dist = report["distribution"]
    assert report["session_count"] == 2 and dist["max_consecutive_days"] == dist["max_consecutive_high_days"] == 2
    a, b = dist["intervals"]
    assert a["gap_ms"] == 11 * 3600000 and "consecutive_high" in a["flags"]
    assert b["gap_ms"] == 0 and dist["unknown_intensity"] == ["c"]
    history = _history([before, first, second], date(2026, 1, 11), {})
    assert history["weeks"][-1]["distribution"]["max_days"] == 2
    assert "event_speed" in str(history["weeks"][-1]["purposes"])


@pytest.mark.parametrize("start,expected", [(None, "order_unknown"), ("2026-01-01T07:30Z", "overlap")])
def test_ambiguous_or_overlap(start, expected):
    """没有时刻不能猜测同日顺序，重叠也不能当作零恢复。"""
    rows = [_row("2026-01-01", "a", start="2026-01-01T07:00Z", end="2026-01-01T08:00Z"),
            _row("2026-01-01", "b", start=start)]
    pair = summarize_load(rows)["distribution"]["intervals"][0]
    assert pair["gap_ms"] is None and expected in pair["flags"]


def test_planned_work():
    """计时跑的估算范围独立展示，组间、趟间不重叠。比赛占位不虚构结束时间。"""
    blocks = [
        dict(type="running", sets=2, reps_per_set=3, distance_m=200, target={"unit": "rpe"},
             between_reps={"duration_s": 60}, between_sets={"duration_s": 120}),
        dict(type="running", purpose="一般耐力", sets=1, reps_per_set=1, duration_s=1800,
             target={"unit": "s_per_km", "min": 300, "max": 360}),
    ]
    items = [dict(id="s1", week=1, date="2026-01-01", start="16:00", kind="training",
                  purpose="专项速度", blocks=blocks, duration_s=3600, high_intensity=True),
             dict(id="s2", week=2, date="2026-01-02", start="09:00", kind="race")]
    one, two = planned_weeks(items, "Asia/Shanghai")
    assert one["timed_run_estimate_m"] == [5000, 6000]
    assert one["work_distance_m"]["value"] == 1200
    assert one["purposes"][0]["recovery_ms"]["value"] == 360000
    assert two["session_count"] == 0 and two["distribution"]["intervals"][0]["gap_ms"] == 16 * 3600000


def test_inference():
    """仅实际工作段参加推断汇总，不能把恢复距离或模型自报数字算进去。"""
    record = load_record(summarize_load([_row("2026-01-01", "a")])["sessions"][0])
    item = dict(id="a", date="2026-01-01", segments=[
        dict(role="work", distance_m=300, seconds=49.17), dict(role="recovery", distance_m=20, seconds=60)])
    finding = dict(activity_ids=["a"], training_purpose="LT2", high_intensity=True, evidence_ids=["R1"])
    result = assessed_load([record], [item], [finding])
    assert result["key_sessions"][0]["work_m"]["value"] == 300
    assert result["key_sessions"][0]["work_ms"]["value"] == 49170
    assert record["high"] is None
    item["confirmed"] = {"groups": [_group()]}
    assert not assessed_load([record], [item], [finding])["key_sessions"]


def test_no_inference_without_evidence():
    """评估缺少来源时不能把猜测写入关键课目的。"""
    item = dict(event_m=None, area="训练方法", finding="无法判断", reason="未知", action="核对",
                activity_ids=["a"], evidence_ids=[], training_purpose="LT1")
    rows, _ = checked_assessment({"readiness": [item]}, {"recent_training": {"key": [{"id": "a"}]}, "sources": []})
    assert rows[0]["finding"] == "无法判断" and "training_purpose" not in rows[0]


def test_high_interval_across_another_session():
    """两次全力刺激之间有别的课时，仍保留两堂之间的真实间隔。"""
    a = _row("2026-01-01", "a", [_group()], "2026-01-01T07:00Z", "2026-01-01T08:00Z")
    b = _row("2026-01-01", "b", start="2026-01-01T10:00Z", end="2026-01-01T11:00Z")
    c = _row("2026-01-02", "c", [_group()], "2026-01-02T07:00Z")
    dist = summarize_load([c, b, a])["distribution"]
    assert dist["intervals"][-1]["gap_ms"] == 20 * 3600000
    assert dist["high_intervals"][0]["gap_ms"] == 23 * 3600000


def test_work_laps_do_not_include_jog():
    """周报保留慢跑恢复，工作段合计排除恢复、热身和放松，不能将两圈当成两趟。"""
    laps = [dict(segment_id=str(n), phase=phase, distance_m=100, duration_ms=30000,
                 recovery_kind="jog" if phase == "recovery" else None)
            for n, phase in enumerate(["warmup", "work", "work", "recovery", "cooldown"])]
    row = _row("2026-01-01", "a", segments=laps)
    row.update(source="coros", distance_m=500)
    report = summarize_load([row])
    assert report["formal_running_m"]["value"] == 300
    work, = report["purposes"]
    assert work["distance_m"]["value"] == 200 and work["reps"] is None
    assert report["sessions_without_purpose"] == 1


def test_planned_exercise_and_unpaced_run():
    """计时动作换算为毫秒，未提供配速的计时跑保留时长。"""
    blocks = [dict(type="strength", exercise="squat", sets=2, amount=8, unit="reps"),
              dict(type="conditioning", exercise="high_knees", sets=2, amount=30, unit="duration"),
              dict(type="running", sets=1, reps_per_set=1, duration_s=600, target={"unit": "rpe"})]
    row = dict(id="s", week=1, date="2026-01-01", start="16:00", kind="training",
               purpose="综合训练", blocks=blocks, duration_s=2400)
    week, = planned_weeks([row], "Asia/Shanghai")
    assert [e["amount"]["value"] for e in week["exercises"]] == [16, 60000]
    assert week["timed_runs_without_pace"] == 1 and week["timed_run_estimate_m"] is None
    assert week["work_distance_m"]["value"] is None and week["work_duration_ms"]["value"] == 600000


def test_needs_review():
    """来源更新后未核对的训练组不参与目的和强度判断，原来的总量仍可见。"""
    row = _row("2026-01-01", "a", [_group()])
    row["needs_review"] = True
    report = summarize_load([row])
    assert report["session_count"] == 1 and report["purposes"] == []
    assert report["distribution"]["unknown_intensity"] == ["a"]


def test_week_coverage():
    """滚动周跨星期一时，不能把一周的确认状态推广到另一周。"""
    start, end = date(2026, 1, 4), date(2026, 1, 10)
    coverage = {"2026-01-05": "complete"}
    assert not coverage_complete(coverage, start, end)
    coverage["2025-12-29"] = "complete"
    assert coverage_complete(coverage, start, end)


def test_adjacent_strength_and_run():
    """次日多趟跑与下肢力量相邻需要关注。未知强度不能自动判定高强度。"""
    strength = _row("2026-01-01", "a", strength_sets=[{"exercise_key": "squat"}])
    run = _row("2026-01-02", "b", [_group(intensity=85)])
    dist = summarize_load([strength, run])["distribution"]
    assert "leg_load" in dist["intervals"][0]["flags"]
    assert dist["high_sessions"] == [] and dist["unknown_intensity"] == ["a", "b"]


def test_cross_week_schedule_and_no_training():
    """跨批次课表复算要标记连续分段跑。只有休息的周不应显示历史课次。"""
    block = dict(type="running", sets=1, reps_per_set=5, distance_m=200,
                 target=dict(unit="s_per_rep", min=31, max=33), between_reps={"duration_s": 180})
    row = dict(id="s1", week=1, date="2026-01-01", start="16:00", kind="training",
               purpose="专项速度", blocks=[block], duration_s=2400)
    rows = [row, dict(row, id="s2", week=2, date="2026-01-02"),
            dict(id="s3", week=3, date="2026-01-09", kind="rest")]
    first, second, third = planned_weeks(rows, "Asia/Shanghai")
    assert first["purposes"][0]["estimated_ms"] == [155000, 165000]
    assert "consecutive_intervals" in second["distribution"]["intervals"][0]["flags"]
    assert not third["distribution"]["intervals"] and not third["distribution"]["days"]


def test_plan_and_history_same_distance():
    """两趟各两百米，热身放松各百米，慢跑恢复五十米。工作量与总量不可相加。"""
    phases = [("warmup", 100), ("work", 200), ("recovery", 50), ("work", 200), ("cooldown", 100)]
    laps = [dict(segment_id=str(i), phase=k, distance_m=m, duration_ms=60000,
                 recovery_kind="jog" if k == "recovery" else None) for i, (k, m) in enumerate(phases)]
    row = dict(_row("2026-01-01", "a", segments=laps), source="coros", distance_m=650)
    week = _history([row], date(2026, 1, 1), {})["weeks"][-1]
    block = dict(type="running", sets=1, reps_per_set=2, distance_m=200,
                 target=dict(unit="rpe"), between_reps=dict(mode="jog", duration_s=60, distance_m=50))
    plan = dict(id="a", week=1, date="2026-01-01", kind="training", purpose="专项",
                warmup_run_m=100, cooldown_run_m=100, blocks=[block])
    for volume in (week["running_volume"], planned_weeks([plan], "Asia/Shanghai")[0]["running_volume"]):
        assert volume["total"]["range_m"] == [650, 650]
        assert volume["work"]["range_m"] == [400, 400]
    del block["between_reps"]["distance_m"]
    total = planned_weeks([plan], "Asia/Shanghai")[0]["running_volume"]["total"]
    assert total["range_m"] is None and total["known_range"] == [600, 600]


def test_planning_missing_total_and_device():
    """手动正式距离不能当作含热身总量。无分圈仍保留设备总量，不把它算成工作段。"""
    rows = [_row("2026-01-01", "a"), dict(_row("2026-01-01", "b"), source="coros", distance_m=7200)]
    volume = _history(rows, date(2026, 1, 1), {})["weeks"][-1]["running_volume"]
    assert volume["total"]["known_range"] == [7200, 7200] and volume["total"]["range_m"] is None
    assert volume["work"]["known_range"] == [5000, 5000] and volume["work"]["range_m"] is None
    assert volume["running_days"] == 1


def test_confirmed_reps_preserve_mixed_distances():
    """保留真实分组，避免把不同趟距平均成不存在的距离。"""
    groups = [_group(), dict(_group(), distance_m_per_rep=250)]
    row = _row("2026-01-01", "a", groups)
    week = _history([row], date(2026, 1, 1), {})["weeks"][-1]
    assert [r[2:] for r in week["confirmed_reps"]] == [[150, 3], [250, 3]]


def test_timed_run_and_race_are_separate():
    """配速推算保留上下限，比赛不混入训练距离，明确无热身跑时保留零。"""
    run = dict(type="running", sets=1, reps_per_set=1, duration_s=600,
               target=dict(unit="s_per_km", min=240, max=300))
    row = dict(id="a", week=1, date="2026-01-01", kind="training", purpose="有氧",
               warmup_run_m=0, cooldown_run_m=100, blocks=[run])
    race = dict(id="b", week=1, date="2026-01-02", kind="race", event_m=800)
    volume = planned_weeks([row, race], "Asia/Shanghai")[0]["running_volume"]
    assert volume["total"]["range_m"] == [2100, 2600] and volume["race_m"] == 800
    assert volume["work"]["range_m"] == [2000, 2500]
