"""比赛目标规则。日期和开跑时间使用运动员本地时区，目标用时统一为毫秒。"""

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from racecoach.domain.intake import IntakeError, SAFE_INTEGER
from racecoach.domain.knowledge import EVENTS

STAGES = ("single", "heat", "semifinal", "final")
UPCOMING = ("scheduled", "pending_qualification")


class Entry(BaseModel):
    """一场具体比赛。已有比赛带原编号，新比赛由后端分配编号。"""

    model_config = ConfigDict(strict=True, extra="forbid")
    id: str | None = Field(None, min_length=1, max_length=128)
    event_m: int
    stage: Literal["single", "heat", "semifinal", "final"]
    local_date: date = Field(ge=date(1000, 1, 1))  # MySQL DATE 支持的最早日期。
    local_start_time: str | None = Field(None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    target_time_ms: int | None = Field(None, gt=0, lt=86400000)
    status: Literal["scheduled", "pending_qualification", "completed", "withdrawn"] = "scheduled"

    @field_validator("event_m")
    @classmethod
    def supported_event(cls, value: int) -> int:
        """比赛与知识检索使用相同的五个正式项目。"""
        if value not in EVENTS:
            raise ValueError("请选择支持的场地中长跑项目。")
        return value


class GoalForm(BaseModel):
    """一次提交一组比赛。同日按数组中的先后顺序，跨日按日期排列。"""

    model_config = ConfigDict(strict=True, extra="forbid")
    version: int | None = Field(None, ge=1, le=SAFE_INTEGER)
    primary_event_m: int | None = None
    entries: list[Entry] = Field(min_length=1)


def _check_schedule(entries: list[Entry], now: datetime) -> None:
    """检查未退出的各场比赛。时间未公布时按同日排列顺序判断，不能猜测具体开跑时间。"""
    previous_stage: dict[int, str] = {}
    last_time: dict[date, str] = {}
    for entry in entries:
        if entry.status == "withdrawn":
            continue
        day, clock = entry.local_date, entry.local_start_time
        event, stage = entry.event_m, entry.stage
        if entry.status == "pending_qualification" and stage not in ("semifinal", "final"):
            raise IntakeError("只有半决赛或决赛可以选择待晋级。")
        if entry.status == "completed":
            if day > now.date() or (day == now.date() and clock and clock > now.strftime("%H:%M")):
                raise IntakeError("尚未开跑的比赛不能标记为已完成。")
        if clock:
            if clock <= last_time.get(day, ""):
                raise IntakeError(f"{day} 的开跑时间重复或顺序有误，请按开跑先后调整。")
            last_time[day] = clock
        prior = previous_stage.get(event)
        if prior:
            if "single" in (prior, stage):
                raise IntakeError(f"{event} 米已选单场，不能再添加同一项目的其他比赛。")
            if STAGES.index(prior) >= STAGES.index(stage):
                raise IntakeError(f"{event} 米轮次重复或先后有误，请按预赛、半决赛、决赛排列。")
        previous_stage[event] = stage


def prepare_goal(form: GoalForm, previous: dict | None, now: datetime) -> tuple[int, list[dict]]:
    """核对原比赛归属、已完成内容和主项。返回最终主项与可入库的有序比赛。"""
    old = {e["id"]: e for e in previous["entries"]} if previous else {}
    seen = set()
    entries = sorted(form.entries, key=lambda e: e.local_date)
    rows = []
    seq = 0
    for item in entries:
        prior = old.get(item.id)
        if item.id is not None:
            if not prior or item.id in seen:
                raise IntakeError("比赛编号重复或不属于当前目标，请重新读取。")
            seen.add(item.id)
        elif item.status == "withdrawn":
            raise IntakeError("尚未保存的比赛请直接移除。")
        row = item.model_dump(mode="json")
        seq = seq + 1 if rows and rows[-1]["local_date"] == row["local_date"] else 1
        row["seq_in_day"] = seq
        if prior and prior["status"] == "completed" and row != prior:
            raise IntakeError("已完成的比赛不能修改或调整顺序。")
        if item.status in UPCOMING and item.local_date < now.date():
            # 允许保留尚未核对结果的旧比赛，但不能把未来的比赛改到过去。
            if not prior or prior["local_date"] != row["local_date"] or prior["status"] not in UPCOMING:
                raise IntakeError("过去的比赛请标为已完成，或选择今天及以后的日期。")
        rows.append(row)
    if seen != old.keys():
        raise IntakeError("请保留已登记的比赛。不再参加时选择退出。")
    _check_schedule(entries, now)
    events = {e.event_m for e in entries if e.status != "withdrawn"}
    primary = form.primary_event_m
    if not events:
        # 取消整个目标后保留原主项作为历史信息，不参与备赛筛选。
        if not previous:
            raise IntakeError("请至少添加一场要参加的比赛。")
        primary = previous["primary_event_m"]
    elif len(events) == 1 and primary is None:
        primary = next(iter(events))
    elif primary not in events:
        raise IntakeError("请从未退出的比赛项目中选择一个主项。")
    return primary, rows


def check_conflicts(rows: list[dict], others: list[dict]) -> None:
    """禁止跨目标重复登记同一场或同一时刻开跑。时间未定只提示日期重叠。"""
    existing = [e for goal in others for e in goal["entries"] if e["status"] != "withdrawn"]
    for row in rows:
        if row["status"] == "withdrawn":
            continue
        for other in existing:
            if row["local_date"] != other["local_date"]:
                continue
            clock = row["local_start_time"]
            if clock and clock == other["local_start_time"]:
                raise IntakeError(f"{row['local_date']} {clock} 已有其他比赛，请核对时间。")
            if row["event_m"] == other["event_m"] and row["stage"] == other["stage"] and (
                    not clock or not other["local_start_time"]):
                raise IntakeError(f"同一天已登记相同的 {row['event_m']} 米比赛，请核对已有目标或补齐开跑时间。")
