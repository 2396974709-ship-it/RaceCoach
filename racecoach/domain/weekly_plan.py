"""校验合并后的周规划。核对日历和依据，不把预计里程当作必须凑足的工作量。"""

import re
from typing import Annotated, Literal

from pydantic import Field, ValidationError, StringConstraints, field_validator

from racecoach.domain.plan_facts import administrative, checked_notes, week_error
from racecoach.domain.plan_outline import InvalidOutline, citation_error
from racecoach.domain.weekly_load import Positive, Text
from racecoach.domain.weekly_overview import Days, Strict


class Amount(Strict):
    """旧版草稿的目的工作量。正式流程不接收预分配。"""

    unit: Literal["m", "min", "sets", "reps"]
    minimum: Positive
    maximum: Positive


class Purpose(Strict):
    """目的可暂不量化。days 按涉及的训练日去重，不限定具体日期。"""

    id: Text
    events_m: list[int]  # 显式空数组表示通用目的，漏填仍需纠错。
    role: Literal["main", "support"]
    kind: Literal["run", "strength", "technique", "conditioning"]
    purpose: Text
    days: Days
    amount: Amount | None = None
    intensity: Text
    recovery: Text
    terms: list[Text] = Field(min_length=1, max_length=5)
    evidence_ids: list[Text] = Field(min_length=1)


    @field_validator("amount", mode="before")
    @classmethod
    def unknown_amount(cls, value):
        """模型有时保留单位但两个端点显式为空，与未量化等价。单端缺失仍需纠错。"""
        if (isinstance(value, dict) and set(value) == {"unit", "minimum", "maximum"}
                and value["minimum"] is None and value["maximum"] is None):
            return None
        # 只换算单位，不补端点，不把布尔值、字符串或非有限量当训练量。
        if isinstance(value, dict) and value.get("unit") == "km":
            ends = (value.get("minimum"), value.get("maximum"))
            if all(type(n) in (int, float) for n in ends):
                return dict(value, unit="m", minimum=ends[0] * 1000, maximum=ends[1] * 1000)
        return value


class MileageBasis(Strict):
    """把原文的原则与个人推导分开，避免把推算出的公里数说成教材规定。"""

    source_id: Text
    principle: Text
    application: Text


class Week(Strict):
    """一个自然连续的计划周，跨阶段时只计算一次。"""

    week: int
    phase_ids: list[Text]
    objective: Text
    training_days: Days
    hard_days: Days
    total_m: list[Positive] | None = Field(default=None, min_length=2, max_length=2)
    # 旧草稿未区分辅助跑，空值表示未知，不能当作没有热身、恢复和放松。
    auxiliary_m: list[Annotated[float, Field(ge=0, allow_inf_nan=False)]] | None = Field(default=None, min_length=2, max_length=2)
    volume_basis: MileageBasis | None = None
    purposes: list[Purpose]
    # 一段理由同时解释历史、阶段与多个训练目的，允许比单个短字段更长。
    basis: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=800)]
    activity_ids: list[Text] = Field(default_factory=list)
    evidence_ids: list[Text] = Field(min_length=1)


class Batch(Strict):
    """一批周规划的严格输出约定，禁止把未完成的周当作完整计划。"""

    status: Literal["draft", "insufficient"]
    weeks: list[Week]
    gaps: list[Text] = Field(default_factory=list)


def needs_event(goal):
    """空项目只适用于通用练习。专项、比赛配速及明确指向某项目的内容仍需绑定项目。"""
    description = f"{goal.purpose} {goal.intensity}"
    return bool(re.search(r"专项|比赛配速|目标配速|竞赛配速|比赛节奏|(?:800|1500|3000|5000|10000)\s*(?:米|m)(?:赛|项目|配速|目标)", description, re.I))


def _recovery_goals(goals, window, entries):
    """赛前专项必须绑定备战项目。仅将赛历可证实的赛后恢复中的旧项目视为背景。"""
    start = window.get("start")
    if not start or not isinstance(goals, list):
        return goals
    prior = {r["event_m"] for r in entries if r.get("local_date") and r["local_date"] < start
             and r.get("status") not in ("cancelled", "withdrawn")}
    active = set(window["events_m"])
    result = list(goals)
    for i, goal in enumerate(goals):
        if not isinstance(goal, dict) or not isinstance(goal.get("purpose"), str):
            continue
        scope = goal.get("events_m")
        if (not isinstance(scope, list) or not all(type(e) is int for e in scope)
                or len(scope) != len(set(scope)) or not set(scope) - active
                or not set(scope) <= prior | active):
            continue
        # 仅处理明确写出的赛后恢复。混合目标保留正在备战的项目，空数组沿用通用训练校验。
        text = goal["purpose"] + " " + str(goal.get("intensity", ""))
        if re.search(r"赛后.*恢复", goal["purpose"]) and not re.search(r"专项|配速|比赛节奏", text):
            result[i] = dict(goal, events_m=[e for e in scope if e in active])
    return result


def calendar_weeks(reply, windows, entries=()):
    """周编号唯一匹配才排序。阶段编号来自本地日历，不依赖模型抄写。"""
    rows = reply.get("weeks")
    if reply.get("status") != "draft" or not isinstance(rows, list):
        return reply
    by_number = {}
    for row in rows:
        if not isinstance(row, dict) or type(row.get("week")) is not int or row["week"] in by_number:
            return reply
        by_number[row["week"]] = row
    if set(by_number) != {w["week"] for w in windows}:
        return reply
    ordered = []
    for window in windows:
        row = dict(by_number[window["week"]])
        # 新周规划只选训练方向。即使模型沿用旧格式，也不让预分配数字进入日课。
        if window.get("work_only"):
            row.pop("auxiliary_m", None)
            if isinstance(row.get("purposes"), list):
                row["purposes"] = [dict(g, amount=None) if isinstance(g, dict) else g
                                   for g in row["purposes"]]
        if "purposes" in row:
            row["purposes"] = _recovery_goals(row["purposes"], window, entries)
        row["phase_ids"] = list(dict.fromkeys(s["id"] for s in window["stages"]))
        if row.get("total_m") == [None, None]:
            row["total_m"] = None
        ordered.append(row)
    return dict(reply, weeks=ordered)


def _week_fields(reply, payload):
    """按原始位置核对独立字段。某个目的缺强度时，其他目的的天数和引用仍可检查。"""
    errors = {}
    rows = reply.get("weeks")
    if reply.get("status") != "draft" or not isinstance(rows, list):
        return errors
    sources = {s["id"]: set(s["allowed_events_m"]) for s in payload["sources"]}
    activities = {a for item in payload["readiness"] for a in item.get("activity_ids", [])}
    for i, (row, window) in enumerate(zip(rows, payload["windows"])):
        if not isinstance(row, dict) or row.get("week") != window["week"]:
            continue
        path = ("weeks", i)
        events = set(window["events_m"])
        for field in ("objective", "basis"):
            if isinstance(row.get(field), str):
                error = week_error(row[field], window, payload["task"].get("entries", []))
                if error:
                    errors[path + (field,)] = error
        days = row.get("training_days")
        if type(days) is int:
            if days > window["max_days"]:
                errors[path + ("training_days",)] = f"最多可训练 {window['max_days']} 天"
            if type(row.get("hard_days")) is int and row["hard_days"] > days:
                errors[path + ("hard_days",)] = "重点日不能超过训练日"
        ids = row.get("activity_ids")
        if isinstance(ids, list) and all(isinstance(k, str) for k in ids) and not set(ids) <= activities:
            errors[path + ("activity_ids",)] = "只可选 readiness 中的活动编号，缺记录时填空数组"
        available = {k: scope & events for k, scope in sources.items() if scope & events}
        goals = row.get("purposes")
        # 周引用与目的引用使用同一校验，后者还必须覆盖所选项目。
        items = [(path, row, set())]
        for j, goal in enumerate(goals if isinstance(goals, list) else []):
            if not isinstance(goal, dict) or administrative(str(goal.get("purpose", ""))):
                continue
            key = path + ("purposes", j)
            if type(days) is int and days > 0 and type(goal.get("days")) is int and not 1 <= goal["days"] <= days:
                errors[key + ("days",)] = f"该目的涉及 1 至 {days} 天"
            scope = goal.get("events_m")
            if not isinstance(scope, list) or not all(type(e) is int for e in scope):
                continue
            if not set(scope) <= events or len(scope) != len(set(scope)):
                errors[key + ("events_m",)] = f"本周只涉及 {sorted(events)}，项目不能重复"
            items.append((key, goal, set(scope)))
        for key, item, scope in items:
            refs = item.get("evidence_ids")
            if isinstance(refs, list) and all(isinstance(k, str) for k in refs):
                candidates = {k: s for k, s in available.items() if not scope or scope & s}
                if error := citation_error(refs, candidates, scope & events):
                    errors[key + ("evidence_ids",)] = error
    return errors


def validate_weekly_plan(reply, payload):
    """一次收集同一批的结构和业务错误。预估里程的偏差留给实际课表复核。"""
    reply = calendar_weeks(reply, payload["windows"], payload["task"].get("entries", []))
    errors = _week_fields(reply, payload)
    try:
        batch = Batch.model_validate(reply)
    except ValidationError as exc:
        problem = InvalidOutline.schema("周规划字段错误", exc)
        errors.update(problem.fields)
        raise InvalidOutline("周规划字段错误：" + "、".join(".".join(map(str, p)) for p in errors),
                             fields=errors) from None
    entries = payload["task"].get("entries", [])
    batch.gaps = checked_notes(batch.gaps, entries)
    if batch.status == "insufficient":
        if batch.weeks or not batch.gaps:
            raise InvalidOutline("缺依据时请返回空 weeks 并说明缺口")
        return batch.model_dump()
    windows = payload["windows"]
    if [w.week for w in batch.weeks] != [w["week"] for w in windows]:
        raise InvalidOutline("周次遗漏、重复或顺序错误")
    for i, (row, window) in enumerate(zip(batch.weeks, windows, strict=True)):
        path = ("weeks", i)
        events = set(window["events_m"])
        if row.total_m:
            row.total_m.sort()
        if row.auxiliary_m:
            row.auxiliary_m.sort()
        if row.volume_basis and row.volume_basis.source_id not in row.evidence_ids:
            errors[path + ("volume_basis", "source_id")] = "跑量依据必须来自本周已引用的资料"
        if bool(row.training_days) != bool(row.purposes) or (not row.training_days and row.total_m):
            raise InvalidOutline(f"第{row.week}周训练天数、目的或距离互相矛盾")
        if row.training_days and not any(t.role == "main" for t in row.purposes):
            raise InvalidOutline(f"第{row.week}周缺少主要训练目的，请依据阶段任务重新选择")
        seen = set()
        for j, goal in enumerate(row.purposes):
            key = path + ("purposes", j)
            if administrative(goal.purpose):
                # 不把管理行为重命名成训练。移到提醒区，不参与负荷计算或课例检索。
                if goal.role == "main" and not any(g.role == "main" and not administrative(g.purpose) for g in row.purposes):
                    raise InvalidOutline(f"第{row.week}周主目的仅为记录或监测，缺少实际训练依据")
                batch.gaps.append(f"第{row.week}周「{goal.purpose}」仅作提醒，不计入训练。")
                continue
            if goal.id in seen:
                errors[key + ("id",)] = "同周目的编号不能重复"
            seen.add(goal.id)
            if not goal.events_m and needs_event(goal):
                errors[key + ("events_m",)] = f"专项训练须选择本周项目 {sorted(events)}，不可留空"
            amount = goal.amount
            if amount:
                if goal.kind == "run" and amount.unit not in ("m", "min"):
                    errors[key + ("amount",)] = "跑步只用米或分钟，无依据可填 null"
                elif amount.unit in ("sets", "reps") and not all(x.is_integer() for x in (amount.minimum, amount.maximum)):
                    errors[key + ("amount",)] = "组数和次数必须是整数"
                amount.minimum, amount.maximum = sorted((amount.minimum, amount.maximum))
    if errors:
        raise InvalidOutline("周目标与日期、项目或依据不符", fields=errors)
    for week in batch.weeks:
        week.purposes = [g for g in week.purposes if not administrative(g.purpose)]
    return batch.model_dump()
