"""核对跨显示时段的连续活动、时间缺失及真实边界。"""

from racecoach.domain.activity_period import display_starts


def activity(key, start, end, day="2026-12-10"):
    """模拟按当地日期保存的已同步活动，时刻使用带时区的 ISO 文本。"""
    return {"activity_id": key, "local_date": day, "timezone": "Asia/Shanghai",
            "starts_at": f"{day}T{start}+08:00" if start else None,
            "ends_at": f"{day}T{end}+08:00" if end else None}


def test_short_gap_chain_keeps_original_period_and_excludes_exactly_thirty_minutes():
    """先按时间排序，7 分钟、连续的小间隔和零间隔贯通，恰好 30 分钟另起。"""
    first = activity("a", "08:30:00", "08:57:00")
    second = activity("b", "09:04:00", "09:23:00")
    third = activity("c", "09:23:00", "09:41:00")
    fourth = activity("d", "10:11:00", "10:32:00")
    actual = display_starts([third, fourth, second, first])
    assert actual["a"] == actual["b"] == actual["c"] == (first["starts_at"], first["timezone"])
    assert actual["d"] == (fourth["starts_at"], fourth["timezone"])
    assert len(actual) == 4


def test_overlaps_unknown_end_and_midnight_never_form_a_link():
    """防止负间隔和无效结束时间误续接，前一晚的时段不会传到新一天。"""
    early = activity("early", "08:40:00", "09:07:00")
    overlap = activity("overlap", "09:04:00", "09:21:00")
    missing = activity("missing", "09:24:00", None)
    after = activity("after", "09:35:00", "10:00:00")
    late = activity("late", "23:40:00", "23:57:00")
    tomorrow = activity("tomorrow", "00:04:00", "00:30:00", "2026-12-11")
    unknown = activity("unknown", None, "00:32:00", "2026-12-11")
    actual = display_starts([after, unknown, early, missing, tomorrow, overlap, late])
    assert actual["overlap"][0] == overlap["starts_at"] and actual["missing"][0] == overlap["starts_at"]
    assert actual["after"][0] == after["starts_at"]
    assert actual["tomorrow"][0] == tomorrow["starts_at"]
    assert actual["unknown"][0] is None
