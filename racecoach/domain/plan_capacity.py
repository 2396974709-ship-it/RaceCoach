"""整周规划和目的分配共用的日期与重点日间隔计算。"""

from datetime import date


def capacity(slots, races, last=None):
    """按最早可行日计算重点日容量，避开比赛、待晋级和相邻重点日。仅作可行性验证。"""
    available = []
    for day in sorted(slots):
        if (last is None or day - last > 1) and all(abs(day - race) > 1 for race in races):
            available.append(day)
            last = day
    return available


def ordinal(day: str) -> int:
    """使用当地日历日做相邻检查，不按跨时区小时数换算。"""
    return date.fromisoformat(day).toordinal()
