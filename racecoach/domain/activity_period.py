"""确定活动在日内列表中的显示时段，保留各条高驰记录的身份和时间。"""

from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PERIOD_GAP = timedelta(minutes=30)


def _known_time(value: str | None) -> datetime | None:
    """只有带时区的有效时间可用于比较相邻活动。"""
    if not value:
        return None
    try:
        instant = datetime.fromisoformat(value)
    except ValueError:
        return None
    return instant if instant.utcoffset() is not None else None


def display_starts(activities: list[dict]) -> dict[str, tuple[str | None, str]]:
    """按日期和开始时间找出连续显示的活动，返回各条所属首条活动的时刻与时区。"""
    days = defaultdict(list)
    starts = {}
    for activity in activities:
        start = _known_time(activity["starts_at"])
        key = activity["activity_id"]
        if start is None:
            starts[key] = (None, activity["timezone"])
            continue
        end = _known_time(activity["ends_at"])
        days[activity["local_date"]].append((start, end if end is not None and end >= start else None, activity))

    for rows in days.values():
        # 时段取连续记录中的第一条。只有相邻记录有可信起止时间且间隔不足 30 分钟才沿用。
        previous_end = None
        anchor = None
        for start, end, activity in sorted(rows, key=lambda row: (row[0], row[2]["activity_id"])):
            if anchor is None or previous_end is None or not timedelta(0) <= start - previous_end < PERIOD_GAP:
                anchor = (activity["starts_at"], activity["timezone"])
            starts[activity["activity_id"]] = anchor
            previous_end = end
    return starts


def display_period(starts_at: str | None, timezone: str) -> str:
    """按活动时区取时段编号，列表和归课校验共用这套边界。"""
    start = _known_time(starts_at)
    if start is None:
        return "unknown"
    try:
        hour = start.astimezone(ZoneInfo(timezone)).hour
    except (ZoneInfoNotFoundError, ValueError):
        return "unknown"
    for boundary, period in ((5, "night"), (9, "early"), (12, "morning"), (18, "afternoon")):
        if hour < boundary:
            return period
    return "evening"
