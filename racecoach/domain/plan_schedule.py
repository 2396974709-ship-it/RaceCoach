"""逐日课表的输入输出约定。程序核对日期、单位和来源，训练合理性留给独立复核。"""

from datetime import date, datetime, timedelta, timezone
from math import isfinite
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic_core import PydanticCustomError
from pydantic import field_validator, BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from racecoach.domain.daily_fields import timed_seconds, without_final_transition
from racecoach.domain.running_volume import recovery_steps, recovery_time
from racecoach.domain.plan_evidence import Evidence, Example
from racecoach.domain.intake import EXERCISES
from racecoach.domain.plan_outline import InvalidOutline
from racecoach.domain.profile import Clock, Venue

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]
Count = Annotated[int, Field(gt=0, le=86400)]
Value = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class _Fields(BaseModel):
    """拒绝陌生字段和隐式单位转换，防止漏掉模型另写的训练量。"""

    model_config = ConfigDict(strict=True, extra="forbid")


class Target(_Fields):
    """上下限使用同一个单位，百分比和主观强度必须说明基准。"""

    min: Value
    max: Value
    unit: Literal["s_per_km", "s_per_rep", "percent", "rpe", "bpm"]
    basis: Text

    @model_validator(mode="after")
    def check_range(self):
        """校验范围方向及量表边界。"""
        if self.min > self.max:
            raise ValueError(f"{self.unit} 下限 {self.min:g} 超过上限 {self.max:g}，请核实原值")
        if self.unit == "rpe" and not 1 <= self.min <= self.max <= 10:
            raise ValueError(f"rpe 只能为 1–10，收到 {self.min:g}–{self.max:g}。"
                             "若对应周目标或依据明确为自评百分比，保留数值并改用 percent，否则按依据核对量表，禁止除以10")
        if self.unit == "s_per_rep" and any(symbol in self.basis for symbol in ("%", "％")) and "估算" in self.basis:
            raise PydanticCustomError("percent_conversion", "不可用主观百分比估算每趟秒数")
        if self.unit == "percent" and self.max > 100:
            raise ValueError("自评用力百分比须在 0 以上且不超过 100")
        return self


class Recovery(_Fields):
    """保留原文恢复方式。until_hr 为每分钟心跳次数，condition 补充执行条件。"""

    mode: Text
    duration_s: Count | None = None
    work_rest_ratio: list[Count] | None = Field(default=None, min_length=2, max_length=2)
    distance_m: Value | None = None
    until_hr: Count | None = None
    condition: Text | None = None
    running: bool | None = None

    @model_validator(mode="after")
    def check_recovery(self):
        """明确连续衔接与缺少说明不同。自定义方式须标明是否产生跑量。"""
        if self.mode == "continuous":
            if self.model_fields_set - {"mode"}:
                raise ValueError("连续衔接不能同时安排恢复")
            return self
        if not any((self.duration_s, self.work_rest_ratio, self.distance_m, self.until_hr, self.condition)):
            raise ValueError("恢复需说明执行量或结束条件")
        if self.until_hr is not None and (self.work_rest_ratio or self.duration_s or self.distance_m) and not self.condition:
            raise ValueError("心率和其他条件并用时须说明何时结束")
        if self.work_rest_ratio and (self.duration_s or self.distance_m):
            raise ValueError("跑休比与固定量不能同时指定")
        if self.mode in ("stand", "passive") and self.distance_m:
            raise ValueError("静止恢复没有移动距离")
        if self.mode in ("walk", "stand", "passive", "jog"):
            if self.running is not None and self.running != (self.mode == "jog"):
                raise ValueError("恢复方式与跑动标记冲突")
        elif self.running is None:
            raise ValueError("自定义恢复方式须说明是否为跑动")
        return self


class SequenceRecovery(_Fields):
    """多项恢复按给定顺序执行，禁止递归嵌套。"""

    steps: list[Recovery] = Field(min_length=1)

    @model_validator(mode="after")
    def check_sequence(self):
        """连续衔接表示无休息，不能再拼接另一项恢复。"""
        if len(self.steps) > 1 and any(s.mode == "continuous" for s in self.steps):
            raise ValueError("不能同时安排连续衔接与恢复")
        return self


def _rest_seconds(rest, work):
    """预约时段只统计能从处方得出的最短恢复秒数。"""
    return recovery_time(rest.model_dump(exclude_none=True), work)[0] if rest else 0


class SourceExample(Example):
    """原始课例可同时记载恢复和说明。仅供对照，不把原例恢复量计入个人课表。"""

    between_reps: Recovery | SequenceRecovery | None = None
    between_sets: Recovery | SequenceRecovery | None = None
    after_block: Recovery | SequenceRecovery | None = None
    note: Text | None = None


class WorkBlock(_Fields):
    """正式练习按本周目的关联资料，组合课可单列辅助刺激。旧草稿读入时允许缺失。"""

    event_m: int | None = None
    goal_id: Text | None = None
    source_id: Text | None = None
    support_ids: list[Text] | None = None
    example_ref: Text | None = None  # 跑步和动作都能引用本课的原例。
    evidence: Evidence | None = None
    purpose: Text | None = None
    subpurpose: Text | None = None  # 组合课新增的辅助刺激，单独统计，不冒充原目标。
    hard: bool | None = None

    @model_validator(mode="after")
    def distinct_sources(self):
        """主依据解释课的安排，补充依据可说明强度或恢复，同一编号只计一次。"""
        if self.support_ids:
            self.support_ids = list(dict.fromkeys(k for k in self.support_ids if k != self.source_id))
        return self


class DistanceBasis(_Fields):
    """模型只选择本批内可比的历史跑，距离与速度均由程序从原记录计算。"""

    activity_ids: list[Text] = Field(min_length=1, max_length=5)
    reason: Text


class Running(WorkBlock):
    """跑步按每趟米数或秒数二选一，最后一趟之后不再重复计入恢复。"""

    example: SourceExample | None = None  # 兼容旧课表的单段原例。
    type: Literal["running"]
    sets: Count
    reps_per_set: Count
    distance_m: Value | None = None
    duration_s: Count | None = None
    target: Target
    distance_basis: DistanceBasis | None = None
    sprint_purpose: Text | None = None
    between_reps: Recovery | SequenceRecovery | None = None
    between_sets: Recovery | SequenceRecovery | None = None
    # 两个不同跑段之间只执行一次，不随本段组数或趟数重复。
    after_block: Recovery | SequenceRecovery | None = None

    @model_validator(mode="before")
    @classmethod
    def empty_recovery(cls, data):
        """仅兼容单趟无恢复的零秒占位。非零或带额外字段仍拒绝。"""
        if isinstance(data, dict) and data.get("sets") == data.get("reps_per_set") == 1:
            rest = data.get("recovery")
            if rest == {"mode": "jog", "duration_s": 0} and type(rest["duration_s"]) is int:
                return {k: v for k, v in data.items() if k != "recovery"}
        return data

    @field_validator("distance_basis", mode="wrap")
    @classmethod
    def optional_estimate(cls, value, handler, info):
        """新版计时跑的估距是可选说明。结构错误时仅移除估距，旧版接口保持原校验。"""
        try:
            return handler(value)
        except ValidationError:
            if info.context and info.context.get("optional_estimate"):
                return None
            raise

    @model_validator(mode="after")
    def check_run(self):
        """核对恢复位置和组次，短跑目的保留资料中的名称。"""
        if (self.distance_m is None) == (self.duration_s is None):
            raise ValueError("每趟应指定米数或秒数之一")
        if self.example_ref and self.example:
            raise ValueError("已引用整课课例，不要重复填写工作段原例")
        if self.target.unit == "s_per_rep" and self.distance_m and self.target.min * 1000 / self.distance_m < 60:
            raise ValueError("每趟秒数与米数数量级异常，请核对单位")
        if self.target.unit == "s_per_rep" and not self.distance_m:
            raise ValueError("每趟目标秒数需对应明确距离")
        # 分开定位两种恢复，避免修正一个缺项时允许覆盖另一个正确值。
        errors = [key for key, count in (("between_reps", self.reps_per_set), ("between_sets", self.sets))
                  if (count > 1) != bool(getattr(self, key))]
        if errors:
            raise PydanticCustomError("rest_mismatch", "趟间或组间恢复与组次不符", {"keys": errors})
        # 仅防止异常数值在换算中溢出，不给各项目设置固定训练强度。
        count = self.sets * self.reps_per_set
        if self.duration_s and self.target.unit == "s_per_km":
            if not isfinite(self.duration_s * count * 1000 / self.target.min):
                raise ValueError("配速换算超出范围")
        for recovery in (self.between_reps, self.between_sets, self.after_block):
            steps = recovery_steps(recovery.model_dump(exclude_none=True)) if recovery else []
            if any(not isfinite(s.get("distance_m", 0) * count) for s in steps):
                raise ValueError("恢复距离超出范围")
        if self.distance_m and not isfinite(self.distance_m * count):
            raise ValueError("工作距离超出范围")
        if self.distance_m and self.target.unit == "s_per_km":
            factor = self.distance_m / 1000
            if not isfinite(count * factor * self.target.max * 1000):
                raise ValueError("用时换算超出范围")
        return self

    def minimum_seconds(self) -> float:
        """计算已知的最短用时。没有配速时只计可确定的恢复，不反推速度。"""
        seconds = self.duration_s or 0
        if self.distance_m and self.target.unit == "s_per_km":
            seconds = self.distance_m * self.target.min / 1000
        if self.target.unit == "s_per_rep":
            seconds = self.target.min
        group = seconds * self.reps_per_set
        work = group * self.sets
        return (work + _rest_seconds(self.between_reps, seconds) * self.sets * (self.reps_per_set - 1)
                + _rest_seconds(self.between_sets, group) * (self.sets - 1) + _rest_seconds(self.after_block, work))


class Exercise(WorkBlock):
    """动作按补录目录使用次数、距离或有效秒数。负重百分比为该动作的 1RM 比例。"""

    type: Literal["strength", "technique", "conditioning"]
    exercise: Text
    exercise_name: Text | None = None
    after_block: Recovery | SequenceRecovery | None = None
    between_sets: Recovery | SequenceRecovery | None = None
    sets: Count
    amount: Value
    unit: Literal["reps", "distance", "duration"]
    rest_s: Count | None = None
    weight_kg: Value | None = None
    percent_1rm: Annotated[float, Field(gt=0, le=100)] | None = None
    intensity: Text

    @model_validator(mode="after")
    def check_exercise(self):
        """校验动作单位、组间休息和负重，原始百分比不换算公斤。"""
        entry = EXERCISES[self.type].get(self.exercise)
        if not entry and not self.exercise_name:
            raise ValueError("目录外动作须提供原文名称")
        if entry and self.exercise_name:
            raise ValueError("已登记动作使用目录名称，避免编号与名称冲突")
        if (entry and self.unit != entry[0] and not self.evidence) or (self.unit == "reps" and not self.amount.is_integer()):
            raise ValueError("动作或单位不匹配")
        if not isfinite(self.amount * self.sets):
            raise ValueError("动作量超出范围")
        if int(self.sets > 1) != int(bool(self.rest_s)) + int(bool(self.between_sets)):
            raise PydanticCustomError("rest_mismatch", "组间恢复与组数不符", {"keys": ["rest_s"]})
        if self.weight_kg or self.percent_1rm:
            if self.type != "strength" or (entry and (len(entry) < 2 or not entry[1])) or (self.weight_kg and self.percent_1rm):
                raise ValueError("负重方式无效")
        return self

    def minimum_seconds(self) -> float:
        """计时动作累加每组时间，其他动作只累计明确的休息时间。"""
        each = self.amount if self.unit == "duration" else 0
        rest = self.rest_s or _rest_seconds(self.between_sets, each)
        return each * self.sets + rest * (self.sets - 1) + _rest_seconds(self.after_block, each * self.sets)


class _Timing(_Fields):
    """计算整课时间只依赖这些字段。其他字段不合格时，这份数据只能用于排错。"""

    date: str
    kind: Literal["training"]
    duration_s: Count
    # 明确各部分所占秒数，无法从动作次数反推的时间保留未知。
    warmup_s: Annotated[int, Field(ge=0, le=86400)] | None = None
    cooldown_s: Annotated[int, Field(ge=0, le=86400)] | None = None
    blocks: list[Annotated[Running | Exercise, Field(discriminator="type")]] = Field(min_length=1)

    @field_validator("blocks", mode="before")
    @classmethod
    def active_transitions(cls, blocks):
        """直接复核和排错时也在解析、计时之前去除末段衔接。"""
        return without_final_transition(blocks)


class Training(_Timing):
    """一次完整训练。混合课按 blocks 顺序执行，整课秒数含热身和放松。"""

    event_m: int
    start: Clock
    venue: Venue
    purpose: Text
    # 仅为模型依据课表给出的计划强度，不能当作训练后的实际感受。
    high_intensity: bool | None = None
    # 零表示明确无跑动，未给出时未知。文字说明不用于猜测距离。
    warmup_run_m: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = None
    cooldown_run_m: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = None
    warmup_ids: list[Text] | None = None
    cooldown_ids: list[Text] | None = None
    warmup: Text
    cooldown: Text
    # E 编号仅在本课有效，每份原例按原文顺序保存全部练习。
    examples: dict[Text, Annotated[list[SourceExample], Field(min_length=1)] | Text] | None = None
    evidence_ids: list[str] = Field(min_length=1)
    reason: Text


class Rest(_Fields):
    """有意安排的休息日须说明原因，不能用来填补资料缺口。"""

    date: str
    kind: Literal["rest"]
    reason: Text


class Batch(_Fields):
    """每批只接收可排日期的训练与休息，比赛和禁练日由本机填写。"""

    status: Literal["draft", "insufficient"]
    sessions: list[Annotated[Training | Rest, Field(discriminator="kind")]]
    gaps: list[Text]


def day_slots(task: dict, day: date) -> list[list[str]]:
    """返回当地可用窗口。仅整周未填时采用下午 12:00 至 18:00 的默认窗口。"""
    prefs = task["availability"]
    weekday = day.isoweekday()
    if weekday in prefs["days_off"]:
        return []
    if weekday in task["default_afternoons"]:
        return [["12:00", "18:00"]]
    result = []
    for slot in prefs["availability"]:
        if slot["weekday"] == weekday:
            if result and result[-1][1] == slot["from"]:
                result[-1][1] = slot["to"]
            else:
                result.append([slot["from"], slot["to"]])
    return result


def calendar_batches(task: dict, phases: list[dict], now: datetime):
    """按开练日起算的七天和阶段边界切分。固定比赛及待晋级占位，同日不另排训练。"""
    races = {}
    for entry in task["entries"]:
        races.setdefault(entry["local_date"], []).append({
            "kind": "reserved" if entry["status"] == "pending_qualification" else "race",
            "entry_id": entry["id"], "date": entry["local_date"], "start": entry["local_start_time"],
            "event_m": entry["event_m"]})
    origin = date.fromisoformat(phases[0]["start"])
    for phase in phases:
        day, last = date.fromisoformat(phase["start"]), date.fromisoformat(phase["end"])
        while day <= last:
            week = (day - origin).days // 7
            end = min(last, day + timedelta(days=6 - (day - origin).days % 7))
            batch = {"week": week + 1, "start": day.isoformat(), "end": end.isoformat(), "slots": {}, "fixed": []}
            for offset in range((end-day).days + 1):
                current = day + timedelta(days=offset)
                key = current.isoformat()
                if key in races:
                    batch["fixed"].extend(races[key])
                    continue
                slots = day_slots(task, current)
                if current == now.date():
                    # 不把已经过去的时段当成可用时间。保留到下一完整分钟。
                    start = (now + timedelta(minutes=1)).strftime("%H:%M")
                    slots = [[max(a, start), b] for a, b in slots if b > start and start != "00:00"]
                if slots:
                    batch["slots"][key] = slots
                else:
                    batch["fixed"].append({"date": key, "kind": "unavailable", "reason": "没有可用训练时段"})
            yield phase, batch
            if end == last:
                break
            day = end + timedelta(days=1)


def _seconds(clock: str) -> int:
    """将当地 HH:MM 转成当天秒数。"""
    return int(clock[:2]) * 3600 + int(clock[3:]) * 60


def _check_time(item: Training, task: dict, slots: list, previous_end: int) -> int:
    """课程必须完整落在一个可用时段内，拒绝重叠与夏令时歧义。"""
    start = _seconds(item.start)
    end = start + item.duration_s
    if start < previous_end or not any(_seconds(a) <= start and end <= _seconds(b) for a, b in slots):
        raise InvalidOutline(f"{item.date} 训练重叠或超出可用时段")
    local = datetime.fromisoformat(item.date + "T" + item.start).replace(tzinfo=ZoneInfo(task["timezone"]))
    finish = local + timedelta(seconds=item.duration_s)
    if any(t.utcoffset() != t.replace(fold=1).utcoffset() for t in (local, finish)) or (
            finish.astimezone(timezone.utc) - local.astimezone(timezone.utc)).total_seconds() != item.duration_s:
        raise InvalidOutline(f"{item.date} 训练遇到夏令时切换，请调整时段")
    return end


def _estimate_speed(block: Running, records: dict, goal: dict) -> list[float]:
    """提取可比跑的平均米速范围，仅作计划估算。是否同类仍由专业复核判断。"""
    if (not block.duration_s or block.target.unit not in ("bpm", "rpe")
            or block.sprint_purpose or goal.get("effort") == "hard"):
        raise InvalidOutline("历史估距仅限非重点的计时心率跑或自评费力程度跑")
    speeds = []
    for key in dict.fromkeys(block.distance_basis.activity_ids):
        ref = records.get(key, {})
        meters, ms = ref.get("distance_m"), ref.get("duration_ms")
        # 间歇整课包含恢复时间，整课均速不能代表工作段配速。
        if (ref.get("kind") != "run" or (ref.get("work_count") or 0) > 1
                or ref.get("recovery_count") or ref.get("recovery_seconds_range")
                or not meters or not ms or meters <= 0 or ms <= 0):
            raise InvalidOutline(f"{key} 缺少可比连续跑的距离或时长，或含分段恢复")
        if block.target.unit == "bpm" and not block.target.min <= (ref.get("avg_hr") or 0) <= block.target.max:
            raise InvalidOutline(f"{key} 的平均心率缺失或不在本次目标区间")
        if block.target.unit == "rpe" and not block.target.min <= (ref.get("rpe") or 0) <= block.target.max:
            raise InvalidOutline(f"{key} 的用力评分缺失或不在目标区间")
        speed = meters * 1000 / ms
        if not isfinite(speed) or speed <= 0 or speed > 1000 / 60:
            raise InvalidOutline(f"{key} 距离或时长单位异常")
        speeds.append(speed)
    return [min(speeds), max(speeds)]


class DayConflict(InvalidOutline):
    """时段或日期冲突，只允许替换指定日期，其他日期仍须参与整周复验。"""

    def __init__(self, message, dates, *, time_only=False):
        """dates 为本批允许重排的当地日期。"""
        super().__init__(message)
        self.dates = set(dates)
        # 仅时段冲突时不开放任何训练处方字段。
        self.time_only = time_only


def _duration_errors(sessions):
    """一次收齐预约不足的日期，确定的总秒数直接复算，未知趟时留给一次集中估时。"""
    errors = {}
    for i, item in enumerate(sessions):
        if not isinstance(item, _Timing):
            continue
        seconds = timed_seconds(item)
        if seconds is not None:
            item.duration_s = seconds
            continue
        minimum = (item.warmup_s or 0) + (item.cooldown_s or 0) + sum(b.minimum_seconds() for b in item.blocks)
        if minimum > item.duration_s:
            errors["sessions", i, "duration_s"] = (
                f"{item.date} 预约 {item.duration_s} 秒，已知分段至少 {minimum:g} 秒，另计无法换算的动作时间。"
                "仅修正整课估时（整数秒），保持工作段和恢复不变。")
    return errors


def checked_batch(reply: dict, payload: dict, *, issues=None) -> list[dict]:
    """收集可定位的问题。传入 issues 时仅返回结构完整的行供后续检查，有错时调用方必须拒绝汇总。"""
    errors = {} if issues is None else issues
    modern = "week_goal" in payload
    context = {"optional_estimate": modern}
    try:
        sessions = Batch.model_validate(reply, context=context).sessions
    except ValidationError as error:
        details = [".".join(map(str, e["loc"])) + " " + e["msg"]
                   for e in error.errors(include_input=False, include_context=False)[:6]]
        problem = InvalidOutline.schema("课表字段错误 " + "；".join(details), error)
        if not modern or not isinstance(reply.get("sessions"), list) or not problem.fields:
            raise problem from None
        errors.update(problem.fields)
        # 有错误的课次仍占据原位置，其他日期的校验和补丁不能因此错位。
        sessions = []
        for row in reply["sessions"]:
            try:
                model = Rest if isinstance(row, dict) and row.get("kind") == "rest" else Training
                sessions.append(model.model_validate(row, context=context))
            except ValidationError:
                # 时长字段能独立解析时继续核对秒数。原始结构错误仍保留，不能交付部分课表。
                try:
                    timing = _Timing.model_validate(row, context=context, extra="ignore")
                except ValidationError:
                    timing = None
                sessions.append(timing)
    batch, prefs = payload["batch"], payload["task"]["availability"]
    days = {day: [] for day in batch["slots"]}
    positions = {id(item): i for i, item in enumerate(sessions) if item is not None}
    for item in sessions:
        if not isinstance(item, (Training, Rest)):
            continue
        if item.date not in days:
            raise InvalidOutline("课表只允许填写 slots 中的日期")
        days[item.date].append(item)
    if modern:
        errors.update(_duration_errors(sessions))
    time_errors = {}
    records = {r["id"]: r for r in payload.get("recent_training", {}).get("key", [])}
    result = []
    trained = 0
    for day, items in days.items():
        if not items and errors:
            continue  # 无法解析的日期不重复报告缺课。
        if not items or len(items) > (2 if prefs["allow_double"] else 1):
            raise InvalidOutline(f"{day} 缺课或超过允许课次")
        if any(isinstance(item, Rest) for item in items):
            if len(items) != 1:
                raise InvalidOutline(f"{day} 休息不能与训练并存")
            result.append(items[0].model_dump())
            continue
        trained += 1
        end = 0
        for item in sorted(items, key=lambda i: i.start):
            path = ("sessions", positions[id(item)])
            # 兼项课按练习所属目标核对出处。主项目仅用于课表展示。
            assigned = {g["goal_id"]: g for g in payload.get("weekly_target", {}).get("targets", [])}
            events = set()
            allowed = set()
            for bi, block in enumerate(item.blocks):
                goal = assigned.get(block.goal_id)
                # 新版允许一堂课服务多个项目，逐段按本段项目核对，稍后再检查目的和阶段。
                event = goal["event_m"] if goal else item.event_m
                if "week_goal" in payload and block.event_m is not None:
                    event = block.event_m
                refs = payload["citations_by_event"].get(str(event), [])
                if event not in payload["phase"]["events_m"] or block.event_m not in (None, event):
                    errors[path + ("blocks", bi, "event_m")] = f"{day} 练习项目与所属目标冲突"
                if goal:
                    block.event_m = event
                    if any(k not in refs or k not in goal["source_ids"]
                           for k in (block.source_id, *(block.support_ids or []))):
                        message = f"{day} {block.goal_id} 必须使用对应项目的资料 {goal['source_ids']}"
                        path = ("sessions", positions[id(item)])
                        # 同一来源还出现在整课引用清单，两处必须保持一致。
                        raise InvalidOutline(message, fields={
                            path + ("blocks", bi, "source_id"): message,
                            path + ("evidence_ids",): "同步整课引用，保留其他练习的有效来源"})
                events.add(event)
                allowed.update(refs)
            if not set((item.warmup_ids or []) + (item.cooldown_ids or [])) <= set(item.evidence_ids):
                errors[path + ("evidence_ids",)] = "热身和放松引用须列入本课依据"
            if item.event_m not in events:
                errors[path + ("event_m",)] = f"{day} 的项目或引用与本阶段不符"
            if not set(item.evidence_ids) <= allowed:
                errors.setdefault(path + ("evidence_ids",), f"{day} 的项目或引用与本阶段不符")
            if issues is None and item.venue not in prefs["venues"]:
                errors[path + ("venue",)] = f"{day} 场地不可用，可选 {prefs['venues']}"
            # 只比较同动作最近一次实测值。档案用克，课表用公斤。
            measured = {}
            for ref in payload["athlete"].get("references", []):
                if ref["type"] == "strength_1rm":
                    key = ref["exercise_key"]
                    if key not in measured or ref.get("measured_on", "") > measured[key].get("measured_on", ""):
                        measured[key] = ref
            for bi, block in enumerate(item.blocks):
                if isinstance(block, Exercise) and block.weight_kg:
                    recent = payload["athlete"].get("recent_weights", {}).get(block.exercise, {})
                    if block.exercise not in measured and not (block.evidence and block.weight_kg * 1000 <= recent.get("grams", 0)):
                        errors[path + ("blocks", bi, "weight_kg")] = "缺少能支持此重量的个人实测或同动作近期记录，请使用相对强度"
                    if block.exercise in measured and block.weight_kg * 1000 > measured[block.exercise]["weight_g"]:
                        errors[path + ("blocks", bi, "weight_kg")] = "负重超过该动作最近实测最大重量，请核对基准"
            if "week_goal" not in payload:
                minimum = (item.warmup_s or 0) + (item.cooldown_s or 0) + sum(b.minimum_seconds() for b in item.blocks)
                if minimum > item.duration_s:
                    raise InvalidOutline(f"{day} 已知热身、练习、恢复及放松时间超过整课")
            try:
                end = _check_time(item, payload["task"], batch["slots"][day], end)
            except InvalidOutline as error:
                time_errors[day] = str(error)
            row = item.model_dump(exclude_none=True)
            # 派生字段不在模型输入约定中，禁止模型直接提交一个凑够周量的估算值。
            for bi, block in enumerate(item.blocks):
                if isinstance(block, Running) and block.distance_basis:
                    # 新流程统一按本人近期记录估距，旧提示词返回的样本编号不能改变取样。
                    if payload.get("automatic_pace"):
                        row["blocks"][bi].pop("distance_basis", None)
                        continue
                    try:
                        target = assigned.get(block.goal_id, {})
                        if "week_goal" in payload and item.high_intensity:
                            target = dict(target, effort="hard")
                        speeds = _estimate_speed(block, records, target)
                    except InvalidOutline as exc:
                        if "week_goal" in payload:
                            # 计时处方仍然有效，距离留空。若有明确米数上限，后续仍须核验。
                            row["blocks"][bi].pop("distance_basis", None)
                            continue
                        raise InvalidOutline.at(str(exc), "sessions", positions[id(item)],
                                                "blocks", bi, "distance_basis") from exc
                    row["blocks"][bi]["estimated_speed_mps"] = speeds
            result.append(row)
    if errors:
        if issues is None:
            raise InvalidOutline("；".join(dict.fromkeys(errors.values())), fields=errors)
        return result
    if time_errors:
        raise DayConflict("；".join(time_errors.values()), list(time_errors), time_only=True)
    if trained > batch["remaining_days"]:
        raise DayConflict("跨阶段累计训练天数超过本周上限", [r["date"] for r in result if r["kind"] == "training"])
    return result
