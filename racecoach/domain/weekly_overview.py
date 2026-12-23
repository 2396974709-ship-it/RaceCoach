"""整周负荷约定。只检查整周规模与可行性，不依赖具体课例、训练日期或每日安排。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from racecoach.domain.plan_outline import InvalidOutline
from racecoach.domain.plan_capacity import capacity, ordinal
from racecoach.domain.weekly_load import Positive, Text

Days = Annotated[int, Field(ge=0, le=7)]


class Strict(BaseModel):
    """拒绝额外字段与隐式转换，避免将排课内容混入整周决策。"""

    model_config = ConfigDict(strict=True, extra="forbid")


class Volume(Strict):
    """整周训练总米数，含热身、放松、恢复慢跑，比赛另计。"""

    minimum: Positive
    maximum: Positive


class Goal(Strict):
    """各类天数可重叠，重点日不重复累计同一天的不同刺激。"""

    synthesis: Text
    week: int
    training_days: Days
    running_days: Days
    hard_days: Days
    strength_days: Days
    total_goal_m: Volume | None
    history_start: str | None
    volume_change: Literal["increase", "maintain", "decrease", "unknown"] | None = None
    objective: Text
    progression: Text
    recovery: Text
    uncertainty: Text
    evidence_ids: list[str] = Field(min_length=1, max_length=8)


class Overview(Strict):
    """依据不足时只列缺项，草稿须一次覆盖整批周次。"""

    status: Literal["draft", "insufficient"]
    weeks: list[Goal]
    gaps: list[Text]


def validate_overview(reply, payload, calendars, last):
    """依据原始日历验证模型提出的周目标。返回结果和下一批可行性检查需要的末个重点日。"""
    try:
        result = Overview.model_validate(reply)
    except ValidationError as exc:
        fields = set(Goal.model_fields) | {"weeks", "status", "gaps", "minimum", "maximum"}
        errors = []
        for error in exc.errors(include_input=False)[:5]:
            path = ".".join(str(k) if isinstance(k, int) or k in fields else "额外字段" for k in error["loc"])
            errors.append(path + " " + error["type"])
        raise InvalidOutline.schema("整周目标字段不符：" + "，".join(errors), exc) from None
    if result.status == "insufficient":
        if not result.gaps or result.weeks:
            raise InvalidOutline("依据不足时只列 gaps，weeks 必须为空")
        return result.model_dump(), last
    windows = payload["windows"]
    if result.gaps or [g.week for g in result.weeks] != [w["week"] for w in windows]:
        raise InvalidOutline("请按原顺序覆盖每个周号，草稿 gaps 为空")
    history = {w["start"]: w for w in payload["running_reference"]["weeks"] if w["training_days"]}
    races = {ordinal(e["local_date"]) for e in payload["task"]["entries"]}
    output = []
    for index, (goal, window) in enumerate(zip(result.weeks, windows, strict=True)):
        number = goal.week
        if (history or goal.history_start is not None) and goal.history_start not in history:
            message = f"第{number}周须引用真实有记录的近期周起始日期，无记录填 null"
            raise InvalidOutline(message, fields={("weeks", index, "history_start"): message})
        valid = {s["id"] for s in payload["sources"] if set(s["allowed_events_m"]) & set(window["events_m"])}
        if not set(goal.evidence_ids) <= valid:
            message = f"第{number}周仅允许引用 {sorted(valid)}"
            raise InvalidOutline(message, fields={("weeks", index, "evidence_ids"): message})
        if not max(goal.running_days, goal.hard_days, goal.strength_days) <= goal.training_days <= window["max_days"]:
            raise InvalidOutline(f"第{number}周各类天数不能超过训练天数，训练天数至多 {window['max_days']}")
        choices = capacity(calendars[number], races, last)
        if goal.hard_days > len(choices):
            raise InvalidOutline.at(f"第{number}周考虑前周和比赛后最多有{len(choices)}个重点训练日", "weeks", index, "hard_days")
        if goal.hard_days:
            last = choices[goal.hard_days - 1]
        volume = goal.total_goal_m
        if volume and (not goal.running_days or volume.minimum > volume.maximum):
            raise InvalidOutline(f"第{number}周跑量范围颠倒或没有跑步日")
        if goal.running_days and not volume and payload["running_reference"]["observed_median_m"]:
            raise InvalidOutline.at(f"第{number}周有历史规模参考，须给出总跑量估计，确无依据则返回缺项", "weeks", index, "total_goal_m")
        # 变化方向只相对实际选择的历史周。设备周可参考，缺失里程不能补零。
        baseline = history.get(goal.history_start)
        comparison = None
        if volume and any(w["meters"] and w["known"] == w["total"] for w in history.values()):
            if not baseline or not baseline["meters"] or baseline["known"] != baseline["total"]:
                raise InvalidOutline.at("请选择已记录跑步距离齐全的参照周，可使用高驰估算", "weeks", index, "history_start")
            meters = baseline["meters"]
            delta = [volume.minimum - meters, volume.maximum - meters]
            direction = "increase" if delta[0] > 0 else "decrease" if delta[1] < 0 else "maintain"
            if goal.volume_change is not None and direction != goal.volume_change:
                message = f"第{number}周相对{meters:g}米为{direction}，请核对方向、理由和范围"
                raise InvalidOutline(message, fields={("weeks", index, "volume_change"): message})
            goal.volume_change = direction
            comparison = dict(baseline_m=meters, delta_m=delta, change_percent=[round(d*100/meters, 2) for d in delta],
                              basis=baseline["basis"], complete=baseline["complete"])
        elif goal.volume_change not in (None, "unknown"):
            raise InvalidOutline.at("没有可比跑量时 volume_change 应为 unknown", "weeks", index, "volume_change")
        output.append({**goal.model_dump(), "volume_change": goal.volume_change or "unknown", "history": baseline, "comparison": comparison})
    return dict(status="draft", weeks=output, gaps=[]), last
