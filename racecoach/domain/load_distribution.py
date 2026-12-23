"""按目的统计工作段，检查相邻训练、连续训练日及需要复核的组合。全程只使用传入的数据。"""

from collections import defaultdict
from collections.abc import Iterable
from datetime import date, timedelta

from racecoach.domain.activity_period import _known_time


def _combine_metrics(metrics: Iterable[dict]) -> dict:
    """合计各组已知数据，并保留缺失的趟数。"""
    items = list(metrics)
    known = sum(item["known"] for item in items)
    return {"value": sum(item["value"] for item in items if item["value"] is not None) if known else None,
            "known": known, "total": sum(item["total"] for item in items)}


def _streak(days: set[str], start: str) -> int:
    """统计本期内达到的最长连续天数，含已读取的前期延续部分。"""
    longest = count = 0
    previous = None
    for day in sorted(days):
        current = date.fromisoformat(day)
        count = count + 1 if previous and current - previous == timedelta(days=1) else 1
        if day >= start:
            longest = max(longest, count)
        previous = current
    return longest


def _order(row: dict) -> tuple:
    """同日按真实时刻排序。未知时刻放在最后，随后整日按无法确定先后处理。"""
    instant = _known_time(row["starts_at"])
    return row["local_date"], instant is None, instant or 0


def _interval(left: dict, right: dict, ambiguous: set[str]) -> dict:
    """恢复从前课结束算到后课开始。时间缺失、重叠与零间隔分别保留。"""
    day, next_day = left["local_date"], right["local_date"]
    begin = _known_time(left["starts_at"])
    end = _known_time(left["ends_at"])
    following = _known_time(right["starts_at"])
    gap, flags = None, []
    if day in ambiguous or next_day in ambiguous:
        flags.append("order_unknown")
    elif end and following and (not begin or end >= begin):
        delta = following - end
        if delta < timedelta():
            flags.append("overlap")
        else:
            gap = delta // timedelta(milliseconds=1)
    else:
        flags.append("time_unknown")

    # 相似刺激只作为复核线索，没有适用的恢复依据时不能自行认定违规。
    days = (date.fromisoformat(next_day) - date.fromisoformat(day)).days
    if days <= 1 and "order_unknown" not in flags:
        if left["high"] and right["high"]:
            flags.append("consecutive_high")
        if left["repeated"] and right["repeated"]:
            flags.append("consecutive_intervals")
        if (left["legs"] and (right["repeated"] or right["legs"] or right["high"])) or (
                right["legs"] and (left["repeated"] or left["high"])):
            flags.append("leg_load")
    return {"from": left["id"], "to": right["id"], "from_date": day, "to_date": next_day,
            "days": days, "gap_ms": gap, "flags": flags}


def distribution(rows: list[dict], previous: list[dict] | None = None) -> dict:
    """每堂课只占一次。previous 为此前记录（可含首日已完成的早训），用于跨周检查，不计入本期课次。"""
    current = sorted(rows, key=_order)
    start = current[0]["local_date"] if current else ""
    # 首日开练前可能已有早训。同一天的记录也要检查，不能当成前一周的里程。
    prior = [r for r in previous or [] if r["local_date"] <= start]
    history = sorted(prior, key=_order)
    ordered = history + current
    by_day = defaultdict(list)
    for item in ordered:
        by_day[item["local_date"]].append(item)
    ambiguous = {day for day, items in by_day.items()
                 if len(items) > 1 and any(not _known_time(i["starts_at"]) for i in items)}
    high_days = {r["local_date"] for r in ordered if r["high"]}
    # 只展示以本期训练为后一堂的间隔，避免把上期内部间隔算进本周。
    sequence = history[-1:] + current
    pairs = [_interval(a, b, ambiguous) for a, b in zip(sequence, sequence[1:])]
    # 中间有轻松课时仍需单独计算两次已知高强度刺激的间隔。
    high = [r for r in ordered if r["high"]]
    current_ids = {r["id"] for r in current}
    high_pairs = [_interval(a, b, ambiguous) for a, b in zip(high, high[1:]) if b["id"] in current_ids]
    return {
        "high_intervals": high_pairs,
        "days": sorted({r["local_date"] for r in current}),
        "max_consecutive_days": _streak(set(by_day), start),
        "max_consecutive_high_days": _streak(high_days, start),
        "high_sessions": [r["id"] for r in current if r["high"]],
        "unknown_intensity": [r["id"] for r in current if r["high"] is None],
        "intervals": pairs,
    }


def purpose_totals(rows: list[dict]) -> list[dict]:
    """按训练类型及目的累计，组数、趟数与课次数分开。同一堂课多个目的只各计一次。"""
    groups = defaultdict(list)
    for row in rows:
        for part in row["parts"]:
            groups[part["kind"], part["purpose"]].append((row, part))
    totals = []
    for (kind, purpose), items in groups.items():
        sessions = {row["id"]: row["local_date"] for row, _ in items}
        total = {"kind": kind, "purpose": purpose, "session_count": len(sessions),
                 "dates": sorted(set(sessions.values()))}
        if kind == "run":
            total["reps"] = sum(part["reps"] for _, part in items) if all(p["reps"] for _, p in items) else None
            for name in ("distance_m", "duration_ms", "recovery_ms"):
                total[name] = _combine_metrics(part[name] for _, part in items)
            # 计时跑和计距跑的估算分别展示，不能把缺少强度基准的段算作零。
            for name in ("estimated_m", "estimated_ms"):
                ranges = [p[name] for _, p in items if name in p]
                if ranges:
                    total[name] = [sum(values) for values in zip(*ranges)]
        totals.append(total)
    return totals
