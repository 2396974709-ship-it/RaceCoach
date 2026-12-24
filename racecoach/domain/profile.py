"""本地运动员档案的录入约定、可比成绩和高驰建议值。"""

import calendar
import json
import re
from datetime import date, timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from racecoach.domain.intake import EXERCISES, SAFE_INTEGER, IntakeError

# 参考距离可以多于正式备赛项目。半马按标准距离换算为米。
SHORT = (50, 100, 150, 200, 300, 400)
SPECIAL = {800: (500, 600, 800, 1000), 1500: (800, 1000, 1200, 1500, 2000),
           3000: (1500, 2000, 3000, 5000), 5000: (2000, 3000, 5000, 10000),
           10000: (3000, 5000, 10000, 21097.5)}
AEROBIC = (3000, 5000, 10000, 21097.5)
DISTANCES = set(SHORT).union(AEROBIC, *SPECIAL.values())
Day = Annotated[int, Field(ge=1, le=7)]
Clock = Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]
Venue = Literal["track", "road", "hill", "treadmill", "gym"]


class Fields(BaseModel):
    """拒绝未知字段和隐式类型转换，避免将字符串、布尔值误当成成绩。"""

    model_config = ConfigDict(extra="forbid", strict=True)


class Personal(Fields):
    """身体信息均可留空。只收出生年份，体重以克保存。"""

    sex: Literal["male", "female"] | None = None
    birth_year: int | None = Field(None, ge=1900, le=9999)
    height_cm: int | None = Field(None, gt=0, le=300)
    weight_g: int | None = Field(None, gt=0, le=999999)


class Training(Fields):
    """按月记录系统训练经历，不从缺少训练记录推断停训。"""

    experience_months: int | None = Field(None, ge=0, le=1200)
    # 阶段描述最近在练什么，与是否停训分开记录。
    recent_stage: Literal["base", "build", "specific", "recovery", "unknown"] | None = None
    stage_duration: Literal["lt2w", "2to4w", "1to2m", "2to3m", "3plus", "unknown"] | None = None
    status: Literal["regular", "returning", "inactive", "unknown"] | None = None
    returned_on: date | None = None


def months_after(start: date, months: int) -> date:
    """按自然月计算复训周年日，月底在短月取最后一天。"""
    years, month = divmod(start.month - 1 + months, 12)
    year = start.year + years
    return date(year, month + 1, min(start.day, calendar.monthrange(year, month + 1)[1]))


def check_stage_duration(training: Training, today: date) -> None:
    """阶段允许晚于复训开始，只检查所选时长的下限，未知时长不作推断。"""
    start = training.returned_on
    if training.status != "returning" or not start:
        return
    duration = training.stage_duration
    if duration == "2to4w":
        earliest = start + timedelta(days=14)
    elif duration in ("1to2m", "2to3m", "3plus"):
        earliest = months_after(start, int(duration[0])) + timedelta(days=int(duration == "3plus"))
    else:
        return
    if today < earliest:
        raise IntakeError("本阶段时长超过了复训至今的时间，请核对恢复训练日期，或选择更短的时长或不确定。")


class Window(Fields):
    """星期一为 1。同日时间用当地时分，跨天须分开设置。"""

    weekday: Day
    start: Clock = Field(alias="from")
    to: Clock


class Preferences(Fields):
    """时间表示可以训练，天数与双练选项限制未来排课，不决定必须练几次。"""

    availability: list[Window] = Field(default_factory=list, max_length=70)
    days_off: list[Day] = Field(default_factory=list, max_length=7)
    allow_double: bool | None = None  # 未回答与明确拒绝双练分开保存。
    max_days: Day | None = None
    venues: list[Venue] = Field(default_factory=list, max_length=5)
    easy_pace_ms_per_km: int | None = Field(None, gt=0, lt=3600000, multiple_of=1000)

    def default_afternoons(self) -> list[int]:
        """整周都没填时段时，仅未禁用的星期可以在下午排课。保留用户原始设置。"""
        if self.availability:
            return []
        return [day for day in range(1, 8) if day not in self.days_off]

    @model_validator(mode="after")
    def validate_schedule(self):
        """同日时段允许首尾相接。没有设置的星期与明确不可练的星期分别保存。"""
        if len(set(self.days_off)) != len(self.days_off) or len(set(self.venues)) != len(self.venues):
            raise ValueError("星期或场地重复。")
        self.availability.sort(key=lambda slot: (slot.weekday, slot.start))
        ends = {}
        for slot in self.availability:
            if slot.weekday in self.days_off or slot.start >= slot.to:
                raise ValueError("请检查可训练日及起止时间，结束时间应晚于开始时间。")
            if slot.start < ends.get(slot.weekday, ""):
                raise ValueError("同一天的训练时段不能重叠。")
            ends[slot.weekday] = slot.to
        return self


class Reference(Fields):
    """每条成绩独立编号。自估使用估计日期，实测与历史最好使用实际完成日期。"""

    id: UUID
    measured_on: date


class RaceTime(Reference):
    """跑步成绩以毫秒记录。旧档案仅支持实测，读取时自动沿用原含义。"""

    type: Literal["race_time"]
    category: Literal["measured", "estimate", "pb"] = "measured"
    distance_m: float
    time_ms: int = Field(gt=0, lt=86400000)
    source: Literal["competition", "test", "unknown"] = "unknown"
    timing: Literal["manual", "electronic", "unknown"] = "unknown"
    start: Literal["standing", "blocks", "flying", "unknown"] = "unknown"

    @model_validator(mode="after")
    def check_distance(self):
        """只允许产品支持的参考距离，保留半马的半米。"""
        if self.distance_m not in DISTANCES:
            raise ValueError("请选择支持的实测距离。")
        if self.category == "estimate" and (self.source, self.timing, self.start) != ("unknown",) * 3:
            raise ValueError("自估成绩不能带有比赛、起跑或计时信息。")
        return self


class Strength(Reference):
    """按动作保存实测单次最大重量，使用补录目录中允许负重的动作。"""

    type: Literal["strength_1rm"]
    exercise_key: str = Field(max_length=64)
    weight_g: int = Field(gt=0, le=1000000)

    @model_validator(mode="after")
    def check_exercise(self):
        """排除未登记动作和仅按时长、次数记录的徒手练习。"""
        entry = EXERCISES["strength"].get(self.exercise_key)
        if not entry or len(entry) < 2 or not entry[1]:
            raise ValueError("请选择支持负重的力量动作。")
        return self


# 两类成绩共用编号、日期和版本，通过 type 选择各自的校验规则。
Record = Annotated[RaceTime | Strength, Field(discriminator="type")]


class ReferenceChange(Fields):
    """只提交一条成绩。版本零表示新增，非零版本配合显式 null 表示删除。"""

    id: UUID
    version: int = Field(ge=0, le=SAFE_INTEGER)
    record: Record | None

    @model_validator(mode="after")
    def check_target(self):
        """编辑时不得把新内容误写到另一条成绩。"""
        if self.record is None and not self.version:
            raise ValueError("删除成绩必须提供原记录版本。")
        if self.record and self.record.id != self.id:
            raise ValueError("成绩编号不一致，请重新打开。")
        return self


class ProfileData(Fields):
    """只包含用户可维护的四部分。缺省值允许新用户不填档案直接使用。"""

    personal: Personal = Field(default_factory=Personal)
    training: Training = Field(default_factory=Training)
    preferences: Preferences = Field(default_factory=Preferences)
    references: list[Record] = Field(
        default_factory=list, max_length=1000)

    def planning_gaps(self) -> dict[str, list[str]]:
        """列出排课前待确认的档案信息。仅供提示，保存草稿和已有业务均不受限。"""
        p, t, prefs = self.personal, self.training, self.preferences
        basic, schedule = [], []
        if not p.sex:
            basic.append("性别")
        if p.birth_year is None:
            basic.append("出生年份")
        if t.experience_months is None:  # 训练经历为零也属于有效回答。
            basic.append("系统训练年限")
        if t.status in (None, "unknown"):
            basic.append("当前训练状态")
        if t.status == "returning" and t.returned_on is None:
            basic.append("恢复训练日期")
        if not prefs.availability and not prefs.default_afternoons():
            schedule.append("可训练时间（整周均不可训练）")
        if prefs.allow_double is None:
            schedule.append("是否接受一日两练")
        if not prefs.venues:
            schedule.append("可用场地")
        return {"basic": basic, "schedule": schedule}

    def check_dates(self, today: date) -> None:
        """在后端按档案时区校验跨栏目关系，保存时不能只检查本次编辑的字段。"""
        year = self.personal.birth_year or 1900
        if year > today.year:
            raise IntakeError("出生年份不能晚于今年。")
        training = self.training
        if training.returned_on and training.status != "returning":
            raise IntakeError("仅恢复训练时可以设置恢复日期。")
        if training.experience_months and training.experience_months > (today.year - year + 1) * 12:
            raise IntakeError("系统训练年限超出了出生年份允许的范围。")
        dates = [r.measured_on for r in self.references]
        if training.returned_on:
            dates.append(training.returned_on)
        if any(d > today or d.year < year for d in dates):
            raise IntakeError("成绩日期和恢复日期应在出生年份至今天之间。")
        if len({r.id for r in self.references}) != len(self.references):
            raise IntakeError("成绩编号重复，请重新读取档案。")
        if len({r.model_dump_json(exclude={"id"}) for r in self.references}) != len(self.references):
            raise IntakeError("已经保存过完全相同的记录。")


class ProfileUpdate(ProfileData):
    """提交一个或多个档案栏目，或单独提交一条成绩。档案版本 0 表示初次建档。"""

    base_revision_id: int = Field(ge=0, le=SAFE_INTEGER)
    details_token: str | None = Field(None, pattern=r"^[0-9a-f]{64}$")
    reference_change: ReferenceChange | None = None

    @model_validator(mode="after")
    def separate_record(self):
        """单条成绩与整栏替换不可混合，防止局部更新导致其他字段丢失。"""
        if self.reference_change and self.model_fields_set.intersection(ProfileData.model_fields):
            raise ValueError("请分开提交档案和成绩。")
        return self


def results(records: list[RaceTime | Strength]) -> list[dict]:
    """同距离、起跑与计时方式才比较。最近按日期，同日取最后登记的一条。"""
    groups = {}
    for item in records:
        # 自估和历史最好单独展示，不能替代近期测试，也不能参与实测排名。
        if isinstance(item, RaceTime) and item.category == "measured":
            groups.setdefault((item.distance_m, item.start, item.timing), []).append(item)
    summary = []
    for key, times in sorted(groups.items()):
        latest = max(reversed(times), key=lambda r: r.measured_on)
        best = min(times, key=lambda r: (r.time_ms, -r.measured_on.toordinal()))
        summary.append({"best_id": str(best.id), "latest_id": str(latest.id), "count": len(times)})
    return summary


def coros_suggestions(data: dict, today: date) -> dict:
    """只提取确认单位的值，不向浏览器返回原始账号资料、昵称或完整生日。"""
    if not isinstance(data, dict):
        return {}
    fields = dict(data["structured"]) if isinstance(data.get("structured"), dict) else {}
    texts = data.get("text")
    for text in texts if isinstance(texts, list) else [texts]:
        if not isinstance(text, str):
            continue
        # 部分 MCP 版本把多行文本又编码成一层 JSON 字符串。
        if text.startswith('"'):
            try:
                text = json.loads(text)
            except ValueError:
                continue
        for line in text.splitlines():
            key, _, value = line.partition(":")
            fields.setdefault(key.strip().lower(), value.strip())
    suggestions = {}
    gender = str(fields.get("gender", "")).lower()
    if gender in ("male", "female"):
        suggestions["sex"] = gender
    birth = str(fields.get("birthday", ""))[:10]
    try:
        birthday = date.fromisoformat(birth)
        if 1900 <= birthday.year and birthday <= today:
            suggestions["birth_year"] = birthday.year
    except ValueError:
        pass
    height = re.fullmatch(r"([0-9]{1,3})(?:\.0+)?\s*cm", str(fields.get("height", "")), re.I)
    weight = re.fullmatch(r"([0-9]{1,3}(?:\.[0-9]{1,3})?)\s*kg", str(fields.get("weight", "")), re.I)
    if height and 0 < int(height[1]) <= 300:
        suggestions["height_cm"] = int(height[1])
    if weight and float(weight[1]) > 0:
        suggestions["weight_g"] = round(float(weight[1]) * 1000)
    return suggestions
