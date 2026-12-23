"""查询按日期展示的训练、活动版本和仅用于高驰归课的时间线。"""

import json
from datetime import date

from racecoach.domain.activity_period import display_period, display_starts
from racecoach.storage.database import Connection

# 手动训练归本地档案。高驰来源和组合训练只对当前绑定账号可见。
VISIBLE_ACTIVITIES_FROM = """
    FROM activity a
    JOIN confirmed_activity_revision r ON r.activity_id=a.id AND r.version=(
        SELECT MAX(v.version) FROM confirmed_activity_revision v
        WHERE v.activity_id=a.id AND v.kind=CASE a.source WHEN 'coros' THEN 'source' ELSE 'manual' END
    )
    WHERE a.profile_id=1 AND (
        (%(include_manual)s AND a.source='manual')
        OR (a.source IN ('coros','combined') AND a.account_ref=%(account)s AND EXISTS (
            SELECT 1 FROM coros_connection c WHERE c.profile_id=a.profile_id AND c.account_ref=a.account_ref
        ))
    )
      AND a.merged_into_activity_id IS NULL AND COALESCE(JSON_VALUE(r.data_json,'$.deleted'), 'false') NOT IN ('1','true')
      AND NOT EXISTS(SELECT 1 FROM training_activity t WHERE t.source_activity_id=a.id)
"""


def list_activities(db: Connection, account: str | None, offset: int, limit: int, *,
                    kind: str | None, start_date: date | None, end_date: date | None,
                    by_day: bool, include_manual: bool = False) -> dict:
    """查询一页训练。按天分页时先找有匹配活动的日期，再读这些日期的完整时间线。"""
    visible = f"""
        SELECT a.id AS activity_id, a.source, r.version, r.local_date, r.distance_m, r.duration_ms,
               r.starts_at,r.ends_at,r.timezone,
               COALESCE(JSON_VALUE(r.data_json, '$.kind'), 'other') AS kind,
               JSON_VALUE(r.data_json, '$.sport_name') AS sport_name,
               json_extract(r.data_json, '$.coros_training_load') AS training_load,
               json_extract(r.data_json, '$.average_pace_ms_per_km') AS average_pace_ms_per_km,
               json_extract(r.data_json, '$.average_heart_rate_bpm') AS average_heart_rate_bpm,
               json_extract(r.data_json, '$.max_heart_rate_bpm') AS max_heart_rate_bpm,
               json_extract(r.data_json, '$.average_cadence') AS average_cadence,
               json_extract(r.data_json, '$.elevation_gain_m') AS elevation_gain_m,
               json_extract(r.data_json, '$.average_power_w') AS average_power_w,
               (SELECT json_extract(s.data_json, '$.has_details') FROM confirmed_activity_revision s
                WHERE s.activity_id=a.id AND s.kind='supplement' ORDER BY s.version DESC LIMIT 1) AS has_supplement,
               (SELECT COUNT(*) FROM training_activity t WHERE t.training_id=a.id) AS member_count,
               EXISTS(SELECT 1 FROM training_activity t JOIN activity_revision v ON v.activity_id=t.source_activity_id
                WHERE t.training_id=a.id AND v.kind='source' AND v.version>t.source_version) AS needs_review
        {VISIBLE_ACTIVITIES_FROM}
          AND (%(start)s IS NULL OR r.local_date BETWEEN %(start)s AND %(end)s)
    """
    kind_filter = "(%(kind)s IS NULL OR kind=%(kind)s)"
    if by_day:
        query = f"""WITH visible AS ({visible}), days AS (
            SELECT DISTINCT local_date FROM visible WHERE {kind_filter}
            ORDER BY local_date DESC LIMIT %(overread)s OFFSET %(offset)s
        ), page_days AS (SELECT local_date FROM days ORDER BY local_date DESC LIMIT %(limit)s)
        SELECT visible.*, EXISTS(SELECT 1 FROM days LIMIT 1 OFFSET %(limit)s) AS more_days
        FROM visible JOIN page_days USING(local_date) ORDER BY local_date DESC,starts_at DESC,activity_id DESC
        """
    else:
        query = f"""SELECT * FROM ({visible}) AS page WHERE {kind_filter}
                    ORDER BY local_date DESC,starts_at DESC,activity_id DESC
                    LIMIT %(overread)s OFFSET %(offset)s"""
    rows = db.execute(query, {
        "account": account, "include_manual": include_manual, "kind": kind,
        "start": start_date.isoformat() if start_date else None, "end": end_date.isoformat() if end_date else None,
        "limit": limit, "overread": limit + 1, "offset": offset,
    }).fetchall()
    has_next = bool(rows and rows[0]["more_days"]) if by_day else len(rows) > limit
    activities = []
    for row in rows if by_day else rows[:limit]:
        item = dict(row)
        item.pop("more_days", None)
        # MySQL 的 JSON_EXTRACT 返回 JSON 文本，恢复原始数字、布尔值和空值。
        for field in ("training_load", "average_pace_ms_per_km", "average_heart_rate_bpm",
                      "max_heart_rate_bpm", "average_cadence", "elevation_gain_m", "average_power_w", "has_supplement"):
            if item[field] is not None:
                item[field] = json.loads(item[field])
        item["has_supplement"] = bool(item["has_supplement"])
        item["needs_review"] = bool(item["needs_review"])
        if item["source"] != "manual":
            item.pop("version")
        activities.append(item)
    if by_day:
        # 手动训练只有日期，归到当天的手动记录栏。时段只用高驰和组合训练计算。
        starts = display_starts([item for item in activities if item["source"] != "manual"])
        activities = [item for item in activities if kind is None or item["kind"] == kind]
        for item in activities:
            anchor = starts.get(item["activity_id"])
            if anchor is not None:
                item["period_starts_at"], item["period_timezone"] = anchor
                item["display_period"] = display_period(*anchor)
    return {"activities": activities, "next_offset": offset + limit if has_next else None}


def day_timeline(db: Connection, account: str, day: str) -> list[dict]:
    """在调用者的事务内读取当天完整时间线，忽略页面运动类型筛选。"""
    rows = db.execute(f"""
        SELECT a.id AS activity_id,r.local_date,r.starts_at,r.ends_at,r.timezone
        {VISIBLE_ACTIVITIES_FROM} AND r.local_date=%(day)s
    """, {"account": account, "include_manual": False, "day": day}).fetchall()
    return [dict(row) for row in rows]
