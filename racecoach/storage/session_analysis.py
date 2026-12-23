"""按用户给出的日期、时段和类型筛选可见训练，锁定用户选中的那一版。"""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from racecoach.domain.session_analysis import SPORTS
from racecoach.domain.activity_period import display_period, display_starts
from racecoach.storage.database import Connection, Row
from racecoach.storage.intake import _timezone
from racecoach.storage.sync_jobs import now_utc
from racecoach.storage.training_load import load_rows

PERIODS = {"early", "morning", "afternoon", "evening", "night"}
MAX_CHOICES = 5


def local_today(db: Connection) -> date:
    """相对日期按本机运动员档案的时区解释，与周报一致。"""
    return now_utc().astimezone(ZoneInfo(_timezone(db))).date()


def _snapshot(row: Row) -> dict:
    """仅保存版本和定位字段。补录、归课状态或来源变化后原选择自动失效。"""
    return {key: row[key] for key in ("activity_id", "local_date", "version", "supplement_version", "needs_review")}


def selected_row(db: Connection, snapshot: dict, *, summary: bool = False) -> Row | None:
    """用周报的可见范围重新查一堂课，禁止读取换绑前账号和已归课的原活动。"""
    day = date.fromisoformat(snapshot["local_date"])
    rows = load_rows(db, day, day, snapshot["activity_id"], summary=summary)
    return rows[0] if rows and _snapshot(rows[0]) == snapshot else None


def _label(row: Row, kind: str) -> str:
    """候选项只在本机展示。日期相同的训练用开始时间、距离或时长区分。"""
    parts = [row["local_date"]]
    if row["starts_at"]:
        start = datetime.fromisoformat(row["starts_at"])
        if start.utcoffset() is not None:
            parts.append(start.astimezone(ZoneInfo(row["timezone"])).strftime("%H:%M"))
    parts.append(SPORTS.get(kind, "其他"))
    if row["source"] != "coros":
        parts.append("手动" if row["source"] == "manual" else "已归课")
    if row["distance_m"] is not None:
        parts.append(f"{row['distance_m']} 米")
    if row["duration_ms"]:
        minutes, seconds = divmod(row["duration_ms"] / 1000, 60)
        parts.append(f"{int(minutes)} 分 {seconds:g} 秒" if minutes else f"{seconds:g} 秒")
    return " · ".join(parts)


def candidates(db: Connection, filters: dict, today: date) -> tuple[str, list[dict]]:
    """只查指定日。没说日期时查近七天。固定查询结果，页面按每页五堂读取。"""
    if not isinstance(filters, dict) or not {"day", "period", "kind"} <= filters.keys():
        return "请提供训练日期，例如“分析昨天的跑步课”。", []
    day, period, kind = (filters[k] for k in ("day", "period", "kind"))
    if (period is not None and (not isinstance(period, str) or period not in PERIODS)
            or kind is not None and (not isinstance(kind, str) or kind not in SPORTS)):
        return "请说明训练日期和类型。", []
    try:
        end = today if day is None else date.fromisoformat(day)
    except (TypeError, ValueError):
        return "请指定一天，例如“分析昨天的训练”。", []
    if end > today:
        return "只能分析已经完成的训练，请检查日期。", []
    start = end if day else end - timedelta(days=6)
    scope = str(end) if day else f"近 7 天（{start} 至 {end}）"
    rows = load_rows(db, start, end, summary=True)
    # 先按全天的连续记录确定时段，再按运动类型过滤，避免改变训练列表中已有的分段。
    anchors = display_starts([dict(row) for row in rows if row["source"] != "manual"])
    choices = []
    for row in rows:
        actual = row["sport_kind"] or "other"
        if kind and actual != kind:
            continue
        anchor = anchors.get(row["activity_id"])
        if period and (not anchor or display_period(*anchor) != period):
            continue
        choices.append({"label": _label(row, actual), "snapshot": _snapshot(row)})
    if not choices:
        hint = " 手动训练通常没有时刻，可以只说日期和类型。" if period else ""
        return f"{scope}没有符合条件的训练，请核对日期或类型。{hint}", []
    return f"{scope}，共 {len(choices)} 堂。请选择要分析的训练。", choices
