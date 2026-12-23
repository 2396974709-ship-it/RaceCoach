"""校验训练表单，并把组次、分圈和用力评分整理成正式训练数据。"""

import json
import re
from collections.abc import Mapping
from datetime import date
from decimal import Decimal, DecimalException, localcontext
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from racecoach.domain.coros_data import ActivityKind, distinct_laps, select_laps

CATALOG = json.loads(Path(__file__).with_name("intake_catalog.json").read_text(encoding="utf-8"))
EXERCISES = {kind: {row[0]: row[2:] for row in rows} for kind, rows in CATALOG["exercises"].items()}
MEASURE_FIELDS = {"reps": "reps_per_set", "distance": "distance_m_per_set", "duration": "active_duration_ms_per_set"}
ENTRY_FIELDS = {"strength": "strength_sets", "technique": "technique_blocks", "conditioning": "conditioning_blocks"}
DISTANCE_SPORTS = {"run", "cycling", "swimming"}
SAFE_INTEGER = 2**53 - 1  # 数值需要在 Python、MySQL 和浏览器之间无损往返。
NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
SPRINT_FIELDS = {"mode", "first", "last", "reps", "distance", "time", "recovery", "purpose", "intensity"}
EXERCISE_FIELDS = {"exercise", "sets", "measure", "amount", "weightUnit", "weight"}
Text = Annotated[str, StringConstraints(strict=True, max_length=64)]
Version = Annotated[int, Field(strict=True, ge=1, le=SAFE_INTEGER)]


class IntakeError(ValueError):
    """携带业务编号、HTTP 状态和可直接展示的训练录入错误。"""

    def __init__(self, message: str, code: str = "invalid_training", status: int = 422):
        """默认表示用户可在表单中修正的错误。冲突和找不到活动时指定状态。"""
        super().__init__(message)
        self.code = code
        self.status = status


class TrainingForm(BaseModel):
    """表单只接收约定字段，防止把高驰原字段或归属信息夹带进补录。"""

    model_config = ConfigDict(extra="forbid")


class EntryForm(TrainingForm):
    """一组短跑或一个动作。保留表单文本，数值转换在业务校验中完成。"""

    kind: Literal["sprint", "strength", "technique", "conditioning"]
    values: dict[Text, Text] = Field(max_length=12)

    @model_validator(mode="after")
    def check_value_fields(self):
        """只接受这类动作表单的已知字段，避免把任意文字当训练数据保存。"""
        allowed = SPRINT_FIELDS if self.kind == "sprint" else EXERCISE_FIELDS
        if self.values.keys() - allowed:
            raise ValueError("动作字段不受支持。")
        return self


class DraftForm(TrainingForm):
    """一堂课的完整可编辑详情。分钟加秒数用于全课用力计算。"""

    entries: list[EntryForm] = Field(default_factory=list, max_length=256)
    rest: list[Text] = Field(default_factory=list, max_length=2048)
    strengthGoal: Text = ""
    rpe: Text = ""
    minutes: Text = ""
    seconds: Text = ""
    multiSprintConfirmed: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)
    lapGroup: Text | None = Field(default=None, exclude_if=lambda value: value is None)


class ManualBasics(TrainingForm):
    """完全手录的活动日期、运动类型和可选距离。跑步距离排除热身和放松。"""

    day: Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$", max_length=10)]
    kind: ActivityKind
    distance: Annotated[int, Field(strict=True, ge=1, le=SAFE_INTEGER)] | None = None

    @field_validator("day")
    @classmethod
    def check_day(cls, value: str) -> str:
        """排除表面格式正确但日历上不存在的日期。"""
        return date.fromisoformat(value).isoformat()


class ManualForm(TrainingForm):
    """新增或修改手工活动。空版本表示新活动，有版本时按该版本修改。"""

    version: Version | None
    basics: ManualBasics
    draft: DraftForm


class SupplementForm(TrainingForm):
    """补充已同步活动。分别核对浏览器看到的高驰版本和已有的补充版本。"""

    source_version: Version
    version: Version | None
    draft: DraftForm


def number(text: str, label: str, *, scale: int = 1, zero: bool = False) -> int | None:
    """读取表单数值并转换单位。留空返回 None，秒与公斤可精确转换为毫秒和克。"""
    if not text:
        return None
    try:
        if not NUMBER.fullmatch(text):
            raise ValueError
        with localcontext() as context:
            context.prec = 80
            value = Decimal(text)
            scaled = value * scale
            if value < 0 or (value == 0 and not zero) or (value > 0 and not scaled):
                raise ValueError
            if scaled > SAFE_INTEGER or scaled != scaled.to_integral_value():
                raise ValueError
            return int(scaled)
    except (DecimalException, ValueError):
        raise IntakeError(f"请检查「{label}」的数值及单位。") from None


def option(mapping: dict, value: str, label: str):
    """从共用目录取得用户所选的业务值，跳过则留空。"""
    if value and value not in mapping:
        raise IntakeError(f"「{label}」请选择列表里的选项。")
    return mapping.get(value)


def source_segments(data: dict) -> list[dict]:
    """只提供可唯一定位的来源分圈。旧记录没有可信分圈时仍可手动补记。"""
    laps = data.get("segments") or []
    if not isinstance(laps, list) or any(not isinstance(lap, dict) for lap in laps):
        return []
    ids = [lap.get("segment_id") for lap in laps]
    if any(not isinstance(key, str) or not 0 < len(key) <= 64 for key in ids) or len(set(ids)) != len(ids):
        return []
    for lap in laps:
        if lap.get("phase") not in (None, "warmup", "work", "recovery", "cooldown"):
            return []
        if any(lap.get(key) is not None and (type(lap[key]) is not int or not 0 <= lap[key] <= SAFE_INTEGER)
               for key in ("distance_m", "duration_ms")):
            return []
    return laps


def source_lap_groups(data: dict) -> list[list[dict]]:
    """整理历史和本次同步的所有可信分圈方案，合并等价的重复分圈。"""
    raw = data.get("coros_lap_groups") or []
    groups = [source_segments({"segments": group}) for group in raw] if isinstance(raw, list) else []
    saved = source_segments(data)
    return distinct_laps(([saved] if saved else []) + [group for group in groups if group])


def preferred_laps(data: dict, distance: int | None) -> list[dict]:
    """兼容既有圈号，旧记录的相同分圈也能立即显示，无需重新同步。"""
    return source_segments(data) or select_laps(source_lap_groups(data), distance) or []


def chosen_laps(data: dict, distance: int | None, group_id: str | None) -> list[dict]:
    """尊重用户明确选择的分圈方案。未选方案时沿用可以确认的首选圈。"""
    if group_id is None:
        return preferred_laps(data, distance)
    for group in source_lap_groups(data):
        if group[0]["segment_id"] == group_id:
            return group
    return []


def sprint_intensity(value: str) -> int | str | None:
    """快捷档位与逐趟精细百分比使用同一格式，100% 统一为全力。"""
    if re.fullmatch(r"(?:[1-9][0-9]?|100)%", value):
        percent = int(value[:-1])
        return "all_out" if percent == 100 else percent
    return option(CATALOG["sprint_intensities"], value, "强度自评")


def effort_data(score: int | None, duration: int | None, source: str | None) -> dict:
    """整课只算一次主观负荷。duration 以毫秒计，评分或时长缺失时留空。"""
    return {"rpe": score, "rpe_source": "self_report" if score is not None else None,
            "session_duration_ms": duration, "session_duration_source": source if duration else None,
            "srpe": duration * score / 60_000 if duration and score is not None else None}

def _selected_laps(values: dict, laps: list[dict]) -> list[dict]:
    """把页面的一基起止圈转换为来源分圈，包含首尾两圈。"""
    first = number(values.get("first", ""), "起始圈")
    last = number(values.get("last", ""), "结束圈")
    if first is None or last is None or not first <= last <= len(laps):
        raise IntakeError("请选择有效的起始圈和结束圈。")
    return laps[first - 1:last]


def _work_runs(laps: list[dict], rests: set[str]) -> list[tuple[list[dict], list[dict]]]:
    """按已知恢复、热身和放松拆开跑动段，并为每趟保留紧随其后的恢复圈。"""
    runs: list[tuple[list[dict], list[dict]]] = []
    current = None
    for lap in laps:
        if lap.get("phase") in {"warmup", "cooldown"}:
            current = None
        elif lap.get("phase") == "recovery" or lap["segment_id"] in rests:
            if current is not None:
                current[1].append(lap)
        else:
            if current is None or current[1]:
                current = ([], [])
                runs.append(current)
            current[0].append(lap)
    return runs


def _sum_laps(laps: list[dict], key: str) -> int | None:
    """整段有缺圈时保留未知。同一项在所有圈都已知时才求和。"""
    values = [lap.get(key) for lap in laps]
    if not values or any(value is None for value in values):
        return None
    total = sum(values)
    return total if total <= SAFE_INTEGER else None


def _sprint(values: dict, group_id: str, laps: list[dict], rests: set[str], used: set[str]) -> tuple[dict, list[dict]]:
    """整理一组短跑及其工作段。使用来源分圈时核对跑动圈没有被其他组占用。"""
    group = {
        "group_id": group_id, "purpose": option(CATALOG["sprint_purposes"], values.get("purpose", ""), "训练目的"),
        "actual_intensity": sprint_intensity(values.get("intensity", "")),
    }
    mode = values.get("mode", "")
    if mode == "":
        reps = number(values.get("reps", ""), "趟数")
        distance = number(values.get("distance", ""), "每趟距离")
        if reps is None or distance is None:
            raise IntakeError("请补上趟数和每趟距离。")
        return {**group, "source": "manual", "work_block_ids": [], "reps": reps, "distance_m_per_rep": distance,
                "duration_ms_per_rep": number(values.get("time", ""), "每趟用时", scale=1000),
                "recovery_ms": number(values.get("recovery", ""), "趟间休息", scale=1000, zero=True)}, []
    if mode != "laps":
        raise IntakeError("请选择有效的分圈记录方式。")
    runs = _work_runs(_selected_laps(values, laps), rests)
    if not runs:
        raise IntakeError("所选分圈里没有跑动圈，请检查休息圈。")
    blocks = []
    for index, (work, recovery) in enumerate(runs, 1):
        ids = [lap["segment_id"] for lap in work]
        if used.intersection(ids):
            raise IntakeError("同一个跑动圈只能归入一个短跑组。")
        used.update(ids)
        blocks.append({
            "work_block_id": f"{group_id}-{index}", "segment_ids": ids, "distance_m": _sum_laps(work, "distance_m"),
            "duration_ms": _sum_laps(work, "duration_ms"), "recovery_ms": _sum_laps(recovery, "duration_ms"),
            "recovery_segment_ids": [lap["segment_id"] for lap in recovery],
        })
    return {**group, "source": "coros_lap", "work_block_ids": [block["work_block_id"] for block in blocks]}, blocks


def _exercise(kind: str, index: int, values: dict) -> dict:
    """按动作选定计量单位。力量重量二选一，技术和体能动作不写重量。"""
    action = values.get("exercise", "")
    if action == "other":
        measure = values.get("measure", "")
        weighted = kind == "strength"
    elif action in EXERCISES[kind]:
        measure, *metadata = EXERCISES[kind][action]
        weighted = bool(metadata and metadata[0])
    else:
        raise IntakeError("请选择动作。")
    if measure and measure not in MEASURE_FIELDS:
        raise IntakeError("请选择动作的每组计量方式。")
    strength = kind == "strength"
    output = {"set_id" if strength else "block_id": f"{kind}-{index}",
              "exercise_key" if strength else "drill_key": action,
              "set_count": number(values.get("sets", ""), "组数")}
    if measure:
        output[MEASURE_FIELDS[measure]] = number(values.get("amount", ""), "每组完成量",
                                                scale=1000 if measure == "duration" else 1)
    unit = values.get("weightUnit", "")
    if unit:
        if not weighted or unit not in {"kg", "percent"}:
            raise IntakeError("此动作的重量选项无效。")
        weight = number(values.get("weight", ""), "重量", scale=1000 if unit == "kg" else 100, zero=unit == "kg")
        if unit == "kg":
            output["added_weight_g"] = weight
        else:
            output["percent_1rm"] = weight / 100 if weight is not None else None
    return output


def revision_data(draft: DraftForm, laps: list[dict], *, allow_empty: bool = True) -> dict:
    """校验并返回一份完整活动明细。仅时长与评分齐全时计算一次 sRPE。"""
    known = {lap["segment_id"] for lap in laps if lap.get("phase") not in {"warmup", "cooldown"}}
    rests = set(draft.rest)
    if not rests <= known:
        raise IntakeError("部分休息圈已无法对上当前活动，请重新选择。")
    if draft.rpe and draft.rpe not in tuple(str(value) for value in range(1, 11)):
        raise IntakeError("全课用力评分须在 1 到 10 之间。")
    score = int(draft.rpe) if draft.rpe else None
    minutes = number(draft.minutes, "全课分钟", zero=True) or 0
    seconds = number(draft.seconds, "另加秒数", zero=True) or 0
    duration = (minutes * 60 + seconds) * 1000 or None
    if seconds > 59 or (duration or 0) > SAFE_INTEGER:
        raise IntakeError("请检查全课时长，另加秒数须在 0 到 59 之间。")
    data = {"schema_version": 1, "draft": draft.model_dump(), **effort_data(score, duration, "user"),
            "strength_goal": option(CATALOG["strength_goals"], draft.strengthGoal, "力量训练目标"),
            "work_blocks": [], "sprint_groups": [], **{key: [] for key in ENTRY_FIELDS.values()}}
    used: set[str] = set()
    for index, entry in enumerate(draft.entries, 1):
        if entry.kind == "sprint":
            group, blocks = _sprint(entry.values, f"sprint-{index}", laps, rests, used)
            data["sprint_groups"].append(group)
            data["work_blocks"].extend(blocks)
        else:
            data[ENTRY_FIELDS[entry.kind]].append(_exercise(entry.kind, index, entry.values))
    has_details = bool(draft.entries or rests or score is not None or duration or data["strength_goal"])
    if not allow_empty and not has_details:
        raise IntakeError("先添加一项要补充的内容。")
    return {**data, "has_details": has_details}


def same_source_session(previous: Mapping[str, object], current: Mapping[str, object], *,
                        previous_kind: str | None, current_kind: str | None) -> bool:
    """核对同一高驰编号的两个来源版本是否仍指向同一堂课。允许设备补齐旧版缺失的开始时刻。"""
    return (previous["timezone"] == current["timezone"] and previous["local_date"] == current["local_date"]
            and previous["starts_at"] in (None, current["starts_at"]) and previous_kind == current_kind)


def rebase_draft(draft: DraftForm, old: list[dict], new: list[dict], *, same_session: bool,
                 same_distance: bool, same_duration: bool) -> DraftForm:
    """来源更新后只带回仍能核对的项目。失效内容留在旧版本，等待用户重新确认。"""
    if not same_session:
        return DraftForm()

    def signature(lap: dict) -> tuple:
        """比较分圈身份、距离、用时和用途，避免圈号相同但含义变化。"""
        return tuple(lap.get(field) for field in ("segment_id", "distance_m", "duration_ms", "phase"))

    by_id = {lap["segment_id"]: signature(lap) for lap in old}
    by_signature = {signature(lap): index for index, lap in enumerate(new)}
    result = draft.model_copy(deep=True)
    result.rest = [key for key in draft.rest if by_id.get(key) in by_signature]
    if not same_duration:
        result.rpe = result.minutes = result.seconds = ""
    result.entries = []
    for entry in draft.entries:
        if entry.kind != "sprint":
            result.entries.append(entry)
        elif entry.values.get("mode") == "laps":
            previous = _selected_laps(entry.values, old)
            start = by_signature.get(signature(previous[0]))
            if start is not None and [signature(lap) for lap in new[start:start + len(previous)]] == [
                signature(lap) for lap in previous
            ]:
                result.entries.append(entry.model_copy(update={"values": {
                    **entry.values, "first": str(start + 1), "last": str(start + len(previous)),
                }}))
        elif same_distance and same_duration:
            result.entries.append(entry)
    return result
