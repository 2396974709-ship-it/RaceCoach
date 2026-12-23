"""将多条高驰活动整理为一堂训练。区分设备记录、确认的实际距离和间隔。"""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from racecoach.domain.intake import CATALOG, SAFE_INTEGER, IntakeError, Text, TrainingForm, Version, effort_data, option, sprint_intensity

ActivityId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
Amount = Annotated[int, Field(strict=True, ge=0, le=SAFE_INTEGER)]
Score = Annotated[int, Field(strict=True, ge=1, le=10)]


class Part(TrainingForm):
    """一段跑动、恢复或其他内容。引用列表使用高驰圈号，用时为毫秒，距离为米。"""

    lap_ids: list[Text] = Field(default_factory=list, max_length=1024)
    phase: Literal["work", "warmup", "cooldown", "recovery", "other", "unknown"]
    distance_m: Amount | None = None
    duration_ms: Amount | None = None
    recovery_kind: Literal["jog", "walk", "stationary"] | None = None
    purpose: Text = ""
    intensity: Text = ""


class Member(TrainingForm):
    """表单选中的一条来源活动及其所见版本。选择的分圈方案按首圈编号标识。"""

    activity_id: ActivityId
    source_version: Version
    supplement_version: Version | None = None
    mode: Literal["whole", "laps", "manual"]
    lap_group: Text | None = None
    parts: list[Part] = Field(min_length=1, max_length=512)


class CombinedForm(TrainingForm):
    """一堂训练的来源顺序、相邻活动之间的确认间隔及整课自评。"""

    version: Version | None
    sources: list[Member] = Field(min_length=2, max_length=50)
    gaps_ms: list[Amount | None] = Field(max_length=49)
    session_duration_ms: Annotated[int, Field(strict=True, ge=1, le=SAFE_INTEGER)] | None = None
    rpe: Score | None = None


def _instant(value: str | None) -> datetime | None:
    """读带时区的设备时刻。旧记录缺时区或格式异常时不能推算活动之间的间隔。"""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


def interval_ms(start: str | None, end: str | None) -> int | None:
    """计算两个绝对时刻之差。任一时刻未知时保留空值。"""
    left, right = _instant(start), _instant(end)
    if left is None or right is None:
        return None
    return round((right - left).total_seconds() * 1000)


def known_sum(values: list[int | None]) -> int | None:
    """全部项目有值时才合计，超出浏览器可无损表达的整数范围时拒绝。"""
    if any(value is None for value in values):
        return None
    total = sum(values)
    if total > SAFE_INTEGER:
        raise IntakeError("训练合计数值过大，请核对距离和用时。")
    return total


def _parts(member: Member, source: dict) -> list[dict]:
    """校验一条来源的分段，生成带原始读数和生效值的记录。"""
    if member.mode == "whole" and len(member.parts) != 1:
        raise IntakeError("整条活动只能对应一段。多趟请按分圈整理，或确认后手工拆分。")
    groups = source["lap_groups"]
    laps = next((group for group in groups if group[0]["segment_id"] == member.lap_group), [])
    if member.mode == "laps" and not laps:
        raise IntakeError("请为活动选择一套可用的分圈。")
    if member.mode != "laps" and member.lap_group is not None:
        raise IntakeError("仅按分圈整理时可以选择分圈方案。")
    cursor = 0
    result = []
    for part in member.parts:
        if part.phase == "work" and source["kind"] != "run":
            raise IntakeError("非跑步活动请选「其他训练」。")
        if part.phase != "work" and (part.intensity or part.purpose):
            raise IntakeError("只有正式跑动段可选择短跑目的和强度。")
        if part.phase != "recovery" and part.recovery_kind is not None:
            raise IntakeError("只有恢复段可选恢复方式。")
        if (part.distance_m == 0 or part.duration_ms == 0) and part.phase == "work":
            raise IntakeError("正式跑动的已知距离和用时须大于零。")
        if member.mode == "laps":
            used = laps[cursor:cursor + len(part.lap_ids)]
            if not used or [lap["segment_id"] for lap in used] != part.lap_ids:
                raise IntakeError("同一活动的分圈须按顺序完整分配，每圈只能用一次。")
            for lap in used:
                phase = lap.get("phase")
                if phase and phase != part.phase:
                    raise IntakeError("选中的圈含不同用途，请分开记录已识别的跑动或恢复圈。")
            cursor += len(used)
            raw_distance = known_sum([lap.get("distance_m") for lap in used])
            raw_duration = known_sum([lap.get("duration_ms") for lap in used])
            readings = [(lap.get("average_heart_rate_bpm"), lap.get("duration_ms")) for lap in used]
            total_hr_time = raw_duration or 0
            average_hr = (round(sum(rate * length for rate, length in readings) / total_hr_time)
                          if total_hr_time and all(rate and length for rate, length in readings) else None)
            max_values = [lap.get("max_heart_rate_bpm") for lap in used]
            max_hr = max(max_values) if all(max_values) else None
        else:
            if part.lap_ids:
                raise IntakeError("只有按分圈整理时可引用圈号。")
            raw_distance = source["distance_m"] if member.mode == "whole" else None
            raw_duration = source["duration_ms"] if member.mode == "whole" else None
            average_hr = source["metrics"].get("average_heart_rate_bpm") if member.mode == "whole" else None
            max_hr = source["metrics"].get("max_heart_rate_bpm") if member.mode == "whole" else None
        distance = part.distance_m if part.distance_m is not None else raw_distance
        duration = part.duration_ms if part.duration_ms is not None else raw_duration
        if part.phase == "work":
            distance, duration = distance or None, duration or None
        pace = round(duration * 1000 / distance) if part.phase == "work" and distance and duration else None
        result.append({
            "source_activity_id": member.activity_id, "segment_ids": part.lap_ids, "phase": part.phase,
            "device_distance_m": raw_distance, "device_duration_ms": raw_duration,
            "distance_m": distance, "duration_ms": duration,
            "distance_source": "confirmed" if part.distance_m is not None else "coros" if raw_distance is not None else None,
            "duration_source": "confirmed" if part.duration_ms is not None else "coros" if raw_duration is not None else None,
            "recovery_kind": part.recovery_kind, "purpose": option(CATALOG["sprint_purposes"], part.purpose, "训练目的"),
            "actual_intensity": sprint_intensity(part.intensity),
            "pace_ms_per_km": pace if pace is not None and pace <= SAFE_INTEGER else None,
            "device_average_heart_rate_bpm": average_hr, "device_max_heart_rate_bpm": max_hr,
        })
    if member.mode == "laps" and cursor != len(laps):
        raise IntakeError("还有分圈未分配，可以先标为「用途待确认」。")
    # 手工拆分只补已知值。设备整段时刻可信时，已填写的分段不能超出活动覆盖范围。
    elapsed = interval_ms(source["starts_at"], source["ends_at"])
    if member.mode == "manual" and elapsed is not None and sum(row["duration_ms"] or 0 for row in result) > elapsed + 1000:
        raise IntakeError("手工分段的已知用时超过该活动的起止时间，请核对或将漏记内容单列。")
    return result


def _timeline(form: CombinedForm, sources: list[dict]) -> tuple[list[dict], bool]:
    """核对活动顺序，按原始来源依次放入分段和用户确认的活动间恢复。"""
    if len(form.gaps_ms) != len(sources) - 1:
        raise IntakeError("每两条相邻活动之间需要一个恢复值，也可以留空。")
    segments = []
    previous_latest = None
    complete_time = True
    for index, (member, source) in enumerate(zip(form.sources, sources)):
        start = _instant(source["starts_at"])
        end = _instant(source["ends_at"])
        if start and previous_latest and start < previous_latest:
            raise IntakeError(f"第 {index + 1} 条活动和前面的活动重叠或时间顺序有误，请核对后再归课。")
        for instant in (start, end):
            if instant is not None:
                previous_latest = max(previous_latest, instant) if previous_latest is not None else instant
        parts = _parts(member, source)
        segments.extend(parts)
        # 用时若和设备起止时间对不上，待确认的暂停不能自动算入全课时长。
        elapsed = interval_ms(source["starts_at"], source["ends_at"])
        member_time = known_sum([row["duration_ms"] for row in parts])
        if elapsed is not None and member_time is not None and abs(elapsed - member_time) > 1000:
            complete_time = False
        if index < len(form.gaps_ms):
            confirmed = form.gaps_ms[index]
            device = interval_ms(source["ends_at"], sources[index + 1]["starts_at"])
            if confirmed is not None and device is not None and device >= 0 and confirmed > device + 1000:
                raise IntakeError(f"第 {index + 1} 条活动后的恢复超过高驰记录之间的实际间隔，请核对。")
            segments.append({"source_activity_id": member.activity_id, "phase": "recovery", "between_activities": True,
                             "duration_ms": confirmed, "device_gap_ms": device, "distance_m": None, "recovery_kind": None})
    if len(segments) > 1024:
        raise IntakeError("训练分段太多，请核对后分开保存。")
    return segments, complete_time


def _running_volume(segments: list[dict], running_ids: set[str]) -> tuple[int | None, bool]:
    """累计已确认的正式跑动与慢跑恢复，跑步段用途或距离缺失时返回已知部分。"""
    distances = []
    complete = True
    for row in segments:
        if row.get("between_activities") or row["source_activity_id"] not in running_ids:
            continue
        phase, recovery = row["phase"], row["recovery_kind"]
        if phase == "work" or (phase == "recovery" and recovery == "jog"):
            if row["distance_m"] is None:
                complete = False
            else:
                distances.append(row["distance_m"])
        elif phase == "unknown" or (phase == "recovery" and recovery is None):
            complete = False
    known = known_sum(distances)
    return (known if complete or distances else None), complete


def _work_details(segments: list[dict]) -> tuple[list[dict], list[dict]]:
    """从后往前读，每趟只连上紧跟它的恢复段。未知恢复与确认的零秒分开保存。"""
    blocks = []
    groups = []
    following_recovery = []
    for index in range(len(segments) - 1, -1, -1):
        segment = segments[index]
        if segment["phase"] == "recovery":
            following_recovery.append(segment["duration_ms"])
            continue
        if segment["phase"] == "work":
            work_id = f"work-{index + 1}"
            blocks.append({"work_block_id": work_id, "source_activity_id": segment["source_activity_id"],
                           "segment_ids": segment["segment_ids"], "distance_m": segment["distance_m"],
                           "duration_ms": segment["duration_ms"],
                           "recovery_ms": known_sum(following_recovery) if following_recovery else None})
            groups.append({"group_id": f"group-{index + 1}", "work_block_ids": [work_id],
                           "purpose": segment["purpose"], "actual_intensity": segment["actual_intensity"]})
        following_recovery.clear()
    return blocks[::-1], groups[::-1]


def _session_duration(segments: list[dict], entered: int | None, can_sum: bool) -> int | None:
    """优先使用已确认的整课时长。分段和恢复齐全时可求和，缺项时留空。"""
    if entered is not None:
        covered = known_sum([row["duration_ms"] for row in segments if row["duration_ms"] is not None])
        if entered + 1000 < covered:
            raise IntakeError("全课时长短于已记录的分段和恢复用时，请核对。")
        return entered
    if can_sum:
        return known_sum([row["duration_ms"] for row in segments]) or None
    return None


def summarize(form: CombinedForm, sources: list[dict]) -> dict:
    """用已确认的内容计算整堂训练。预览与存储调用此处得到同样的逐趟和整课数据。"""
    segments, can_sum = _timeline(form, sources)
    running_ids = {source["activity_id"] for source in sources if source["kind"] == "run"}
    volume, volume_complete = _running_volume(segments, running_ids)
    duration = _session_duration(segments, form.session_duration_ms, can_sum)
    blocks, groups = _work_details(segments)
    return {"schema_version": 1, "form": form.model_dump(), "segments": segments,
            "kind": "run" if running_ids else sources[0]["kind"],
            "work_blocks": blocks, "sprint_groups": groups,
            "duration_complete": duration is not None, "running_distance_complete": volume_complete,
            "running_distance_m": volume,
            **effort_data(form.rpe, duration, "user" if form.session_duration_ms is not None else "confirmed_parts")}
