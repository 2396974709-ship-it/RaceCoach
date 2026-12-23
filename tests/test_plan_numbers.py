"""周计划的计算边界与真实失败形状回归，数据均为构造样本。"""

from racecoach.domain.plan_numbers import explicit_limit, normalize_allocation, week_changes


def test_lower_week_cannot_hide_jump_behind_history():
    """两周都低于历史基准，仍必须识别从低量周到下一周的增长。"""
    weeks = [dict(week=i, total_goal_m=dict(minimum=a, maximum=b), hard_days=i)
             for i, a, b in [(2, 30000, 42000), (3, 60000, 75000)]]
    week_changes(weeks, 80000)
    diff = weeks[1]["changes"]
    assert diff["minimum_increase_m"] == 18000
    assert diff["vs_previous_pct"] == 87.5
    assert diff["vs_median_pct"] < 0 and diff["hard_day_delta"] == 1


def test_unknown_baseline_and_missing_week():
    """分母为零或上周缺失时，不虚构增长率。"""
    weeks = [dict(week=i, total_goal_m=dict(minimum=0, maximum=0), hard_days=0) for i in [1, 2, 4]]
    week_changes(weeks, None)
    assert weeks[1]["changes"]["vs_previous_pct"] is None
    assert "previous_week" not in weeks[2]["changes"]


def test_convert_per_day_and_keep_exclusive_limit():
    """按不同日期合计，不篡改模型原稿，不把严格小于改成小于等于。"""
    target = dict(kind="run", unit="m", dates=["2027-01-01", "2027-01-03"], sessions=2,
                  per_day_min_m=800, per_day_max_m=1100, quote="W7.1",
                  evidence=dict(max_work_m=1200, inclusive=True, per_session=dict(unit="m", minimum=0, maximum=1200)))
    raw = dict(status="draft", weeks=[dict(targets=[target])])
    data = dict(sources=[dict(passages={"W7.1": "总距离＜1.2公里"})])
    converted = normalize_allocation(raw, data)
    row = converted["weeks"][0]["targets"][0]
    assert (row["minimum"], row["maximum"], row["dose_days"]) == (1600, 2200, 2)
    assert row["evidence"] == dict(kind="limit", max_work_m=1200, inclusive=False)
    assert "sessions" not in row and target["sessions"] == 2
    assert normalize_allocation(converted, data) == converted
    assert explicit_limit("总距离≤1.2公里，另一方案总距离<1公里") is None
    assert explicit_limit("总距离≤1.2公里") == (1200, True)
