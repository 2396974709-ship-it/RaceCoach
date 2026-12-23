"""从同一版数据库读取近期训练，供负荷页面和后续计划使用。"""

from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from racecoach.domain.intake import IntakeError
from racecoach.domain.training_load import _session, load_record, summarize_load
from racecoach.storage.database import Connection, Row
from racecoach.storage.activity_list import VISIBLE_ACTIVITIES_FROM
from racecoach.storage.intake import _timezone, _transaction
from racecoach.storage.sync_jobs import now_utc


def read_coverage(db: Connection, zone: str, start: date, end: date) -> dict:
    """取覆盖所查日期的各自然周最新确认结果。没有确认的周保持未知。"""
    monday = start - timedelta(days=start.weekday())
    return dict(db.execute("""SELECT week_start,status FROM training_week_coverage
        WHERE profile_id=1 AND timezone=%s AND week_start BETWEEN %s AND %s ORDER BY version""",
        (zone, monday, end)).fetchall())


def coverage_complete(coverage: dict, start: date, end: date) -> bool:
    """滚动周可能横跨两个自然周，只有涉及的周都确认齐全才可认为记录完整。"""
    monday = start - timedelta(days=start.weekday())
    return all(coverage.get((monday + timedelta(days=n)).isoformat()) == "complete"
               for n in range(0, (end - monday).days + 1, 7))


def read_training_load(path: Path, start: date | None, end: date | None) -> dict:
    """按档案时区查起止日（含首尾）。默认本周，最长可一次查八周。"""
    if (start is None) != (end is None):
        raise IntakeError("请同时指定统计的开始和结束日期。")
    with _transaction(path) as db:
        zone = _timezone(db)
        today = now_utc().astimezone(ZoneInfo(zone)).date()
        monday = today - timedelta(days=today.weekday())
        if start is None:
            start, end = monday, monday + timedelta(days=6)
        if not 0 <= (end - start).days < 56:
            raise IntakeError("报告日期须按先后排列，范围最多 56 天。")
        rows = load_rows(db, start, end)
        complete = coverage_complete(read_coverage(db, zone, start, end), start, end)
        # 同一读事务内回看七天，只用于检查跨周衔接，不影响本周跑量、负荷或课次。
        earliest = start - timedelta(days=min(7, start.toordinal() - 1))
        before = load_rows(db, earliest, start - timedelta(days=1)) if earliest < start else []
        previous = [load_record(_session(row)) for row in before]
    return {"records_complete": complete, "period_start": start.isoformat(), "period_end": end.isoformat(),
            "current_week_start": monday.isoformat(), "timezone": zone, **summarize_load(rows, previous=previous)}


def load_rows(db: Connection, start: date, end: date, activity_id: str | None = None, *,
              summary: bool = False) -> list[Row]:
    """周报和单课分析使用相同的可见记录、归课去重及补录版本。日期含首尾。"""
    account = db.execute("SELECT account_ref FROM coros_connection WHERE profile_id=1").fetchone()
    # 与训练列表共用可见规则。归课成员、已删除记录和以前账号的高驰数据不会重复进入报告。
    # 选课和版本复查只需要类型、基础摘要与版本号，不取补录正文和个人指标。
    detail = "JSON_VALUE(r.data_json,'$.kind') AS sport_kind" if summary else "r.data_json"
    supplement = "" if summary else """s.base_version,s.data_json AS supplement_json,
               b.local_date AS base_day,b.timezone AS base_timezone,b.starts_at AS base_start,
               JSON_VALUE(b.data_json,'$.kind') AS base_kind,"""
    return db.execute(f"""
        WITH visible AS (
            SELECT a.id AS activity_id,a.source,r.version,r.local_date,r.starts_at,r.ends_at,r.timezone,
                   r.distance_m,r.duration_ms,{detail}
            {VISIBLE_ACTIVITIES_FROM}
              AND (%(activity)s IS NULL OR a.id=%(activity)s)
              AND r.local_date BETWEEN %(start)s AND %(end)s
        )
        SELECT visible.*,
               s.version AS supplement_version,{supplement}
               EXISTS(SELECT 1 FROM training_activity t JOIN activity_revision v ON v.activity_id=t.source_activity_id
                      WHERE t.training_id=visible.activity_id AND v.kind='source'
                        AND v.version>t.source_version) AS needs_review
        FROM visible LEFT JOIN confirmed_activity_revision s
          ON visible.source='coros' AND s.activity_id=visible.activity_id AND s.version=(
             SELECT MAX(x.version) FROM confirmed_activity_revision x
             WHERE x.activity_id=visible.activity_id AND x.kind='supplement'
          )
        LEFT JOIN activity_revision b
          ON b.activity_id=s.activity_id AND b.version=s.base_version AND s.base_version<>visible.version
        ORDER BY visible.local_date DESC,visible.starts_at DESC,visible.activity_id
    """, {"account": account[0] if account else None, "include_manual": True, "activity": activity_id,
        "start": start.isoformat(), "end": end.isoformat()}).fetchall()
