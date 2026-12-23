"""校验每周训练目标。只核对可计算的事实，训练剂量由本次适用资料和个人情况决定。"""

import re
from datetime import date, timedelta
from itertools import combinations
from racecoach.domain.plan_capacity import capacity, ordinal
from unicodedata import normalize
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from racecoach.domain.plan_outline import InvalidOutline
from racecoach.domain.plan_evidence import Evidence, SessionRange

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class VolumeConflict(InvalidOutline):
    """周量与可支持的分项总量完全不相交，保留实际推导值供上游复核。"""

    def __init__(self, message, volume, fields=None):
        """volume 为已含前段和辅助跑的整周可实现范围。"""
        super().__init__(message, fields=fields)
        self.volume = volume


class MileageConflict(VolumeConflict):
    """只允许重估指定轻松跑，区间为该目的每个跑步日的平均工作米数。"""

    def __init__(self, message, fields, count, floor, ceiling, volume):
        """提供均摊后的算术边界，不自动认定该距离适合运动员。"""
        super().__init__(message, volume, fields)
        self.per_day = dict(count=count, min_m=floor / count, max_m=ceiling / count)


class DateConflict(InvalidOutline):
    """仅日期组合不可行，允许保留模型的原始剂量和资料，单独修正日期。"""


def apply_dates(draft: dict, patch: dict) -> dict:
    """只按原目标顺序替换日期，完整校验仍由 checked_weekly 负责。"""
    week, = draft["weeks"]
    targets = week["targets"]
    dates = patch.get("dates")
    if set(patch) != {"dates"} or not isinstance(dates, list) or len(dates) != len(targets):
        raise InvalidOutline("日期修正须与原目标逐项对应")
    updated = [dict(t, dates=days) for t, days in zip(targets, dates, strict=True)]
    return dict(draft, weeks=[dict(week, targets=updated)])


def date_shortfall(draft: dict, payload: dict) -> str:
    """可证明重点课次数不足时解释原因，搜索超限与确实无解分开报告。"""
    goal = payload["overall_goals"][0]
    later = goal["later_days"]
    window = payload["windows"][0]
    if "later_hard_dates" in window:
        # 后段有空不代表每天都能练强度。按比赛和跨周预留后的最宽松上限计算。
        later = min(later, len(capacity({ordinal(d) for d in window["later_hard_dates"]}, set())))
    # 非空段至少占一个训练日，后段能用的天数还受整周剩余训练日限制。
    if draft["weeks"][0]["targets"] and "training_days" in goal["remaining"]:
        later = min(later, max(0, goal["remaining"]["training_days"] - 1))
    needed = goal["remaining"]["hard_days"] - later
    possible = 0
    for item in draft["weeks"][0]["targets"]:
        if item["effort"] != "hard":
            continue
        limit = item["evidence"].get("per_session")
        if item["unit"] in ("sessions", "qualitative"):
            possible += len(item["dates"])
        elif limit and limit["unit"] == item["unit"] and item.get("maximum") is not None:
            # 一周至多七天，直接比较下限，避免除法舍入将恰好够用的次数算少。
            possible += sum(limit["minimum"] * n <= item["maximum"] + 1e-9 for n in range(1, 8))
        else:
            return ""
    if possible < needed:
        return (f"第{goal['week']}周本段至少需要{needed}个重点日，现有重点目标按单课下限和合计上限"
                f"最多支持{possible}天。需要重新核对重点目标及依据，不能只移动日期。")
    return ""


def date_options(draft: dict, payload: dict) -> list:
    """按目标组合可用日期。保留原次数优先，允许多项一起移动，最终仍走完整校验。"""
    targets = draft["weeks"][0]["targets"]
    window = payload["windows"][0]
    goal = payload["overall_goals"][0]
    slots = sorted(window["slots"])
    # 跨周重点日和固定比赛会排除相邻日，先剔除这些日期，避免把搜索预算耗在无解分支上。
    blocked = _occupied_dates(payload)
    hard_slots = [d for d in window.get("hard_dates", slots)
                  if all(abs(ordinal(d) - ordinal(b)) > 1 for b in blocked)]
    choices = []
    # 先处理可选日期较少的重点课，再放跑步与力量。同日可有多项目的，按并集计数。
    order = sorted(range(len(targets)), key=lambda i: (
        targets[i]["effort"] != "hard", targets[i]["kind"] != "run", -len(targets[i]["dates"])))
    days = [None] * len(targets)
    visited = 0

    def place(index, assigned, changes):
        """递归放置至多八项目标。超出搜索预算就停止，未通过校验的方案一律不返回。"""
        nonlocal visited
        if index == len(order):
            option = list(days)
            try:
                checked_weekly(apply_dates(draft, {"dates": option}), payload, dates_only=True)
            except InvalidOutline:
                return
            if option not in choices:
                choices.append(option)
            return
        i = order[index]
        target = targets[i]
        hard = target["effort"] == "hard"
        allowed = hard_slots if hard else slots
        old = set(target["dates"])
        # 课次数本身是剂量时，禁止以增减课次解决日期冲突。
        sizes = [len(old)]
        if changes and not target.get("dose_days") and target["unit"] not in ("sessions", "qualitative"):
            sizes.extend(n for n in range(1, len(allowed)+1) if 0 < abs(n - len(old)) <= changes)
        candidates = [d for n in sizes for d in combinations(allowed, n)]
        occupied = {d for t in assigned if t["effort"] == "hard" for d in t["dates"]}
        # 在允许调整次数的轮次里优先分散跑步，避免把多种跑步刺激集中到同一天。
        running = {d for t in assigned if t["kind"] == "run" for d in t["dates"]}
        candidates.sort(key=lambda d: (abs(len(d)-len(old)), len(occupied.intersection(d)),
                                       len(running.intersection(d)) if target["kind"] == "run" else 0,
                                       len(old.symmetric_difference(d))))
        for dates in candidates:
            if visited >= 10000 or len(choices) >= 12:
                return
            visited += 1
            if any(t["event_m"] == target["event_m"] and t["kind"] == target["kind"]
                   and t["purpose"] == target["purpose"] and set(dates).intersection(t["dates"])
                   for t in assigned):
                continue
            proposed = [*assigned, dict(target, dates=list(dates))]
            left = remaining_goal(goal, proposed)
            if min(left.values()) < 0:
                continue
            # 本类目标已经放完时，不能再指望其他种类的目标补齐天数。
            # 提前剪枝，避免在只有一个重点日的分支上穷举全部轻松课。
            pending = [targets[j] for j in order[index+1:]]
            possible = {"training_days": bool(pending),
                        "running_days": any(t["kind"] == "run" for t in pending),
                        "strength_days": any(t["kind"] == "strength" for t in pending),
                        "hard_days": any(t["effort"] == "hard" for t in pending)}
            if any(n > goal["later_days"] and not possible[k] for k, n in left.items()):
                continue
            if hard:
                selected = sorted(ordinal(d) for d in occupied.union(dates))
                if any(b-a < 2 for a, b in zip(selected, selected[1:])):
                    continue
            days[i] = list(dates)
            place(index + 1, proposed, changes - abs(len(dates) - len(old)))

    # 依次尝试保持次数、增减一次、再到需要同时调整多项的情况。
    for changes in (0, 1, 2, 7):
        visited = 0
        place(0, goal["prior"], changes)
        if choices:
            break
    return choices


class _Fields(BaseModel):
    """拒绝额外字段和隐式类型转换，避免错误的量或单位被忽略。"""

    model_config = ConfigDict(strict=True, extra="forbid")


class Estimate(_Fields):
    """个体化判断须说明适用条件和变化理由，不能冒充原文规定。"""

    history_start: str | None = None
    conditions: Text
    rationale: Text


class VolumeGoal(Estimate):
    """该计划周在本阶段的训练总米数，先于单课分配确定，固定比赛另计。"""

    minimum: Positive
    maximum: Positive
    evidence_ids: list[str] = Field(min_length=1, max_length=8)


class Target(_Fields):
    """同一项目、类别和目的在本段只累计一次。日期指涉及此目的的训练日。"""

    event_m: int
    kind: Literal["run", "strength", "technique", "conditioning"]
    purpose: Text
    evidence: Evidence
    dates: list[str] = Field(min_length=1, max_length=7)
    dose_days: int | None = Field(default=None, ge=1, le=7)
    unit: Literal["m", "min", "sets", "reps", "sessions", "qualitative"]
    minimum: Positive | None = None
    maximum: Positive | None = None
    estimate: Estimate | None = None
    effort: Literal["easy", "moderate", "hard"]
    quote: Text
    intensity_basis: Text
    recovery: Text
    reason: Text
    evidence_ids: list[str] = Field(default_factory=list, max_length=8)
    terms: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]] = Field(
        min_length=1, max_length=5)


Meters = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class DistancePlan(_Fields):
    """本段距离拆分。按米计的工作跑由目标复算，其他工作跑仅在有依据时估距。"""

    warmup_m: Meters
    cooldown_m: Meters
    recovery_m: Meters
    other_work_m: Meters
    basis: Text


class Week(_Fields):
    """同一周跨阶段时分段给出目标，共用本周的训练天数限制。"""

    week: int
    start: str
    end: str
    progression: Text
    distance_plan: DistancePlan | None = None
    total_goal_m: VolumeGoal | None = None
    targets: list[Target] = Field(max_length=8)
    rest_reason: Text | None = None


class Reply(_Fields):
    """资料不足时只能给出缺项，不交付半份周目标。"""

    status: Literal["draft", "insufficient"]
    weeks: list[Week]
    gaps: list[Text]


def output_fields() -> dict:
    """从校验模型生成字段清单，问号表示可省略，避免提示词与代码分别维护两套字段名。"""
    return {name: [key if field.is_required() else key + "?" for key, field in model.model_fields.items()]
            for name, model in (("root", Reply), ("weeks[]", Week), ("targets[]", Target), ("evidence", Evidence), ("per_session", SessionRange),
                                ("estimate", Estimate), ("total_goal_m", VolumeGoal))}


def _field_errors(exc: ValidationError) -> str:
    """一次反馈多处格式问题，只回传已知路径，不把模型自行添加的文本拼进指令。"""
    fields = {key for model in (Reply, Week, DistancePlan, Target, Evidence, SessionRange, Estimate, VolumeGoal) for key in model.model_fields}
    fields.add("running_m")
    hints = {"greater_than": "必须大于0，未安排的目标请移除", "missing": "缺少必填字段",
             "extra_forbidden": "此层不允许该字段，gaps 只在最外层", "string_too_long": "请缩短到约定长度",
             "string_too_short": "不能为空", "literal_error": "请按约定枚举填写"}
    messages = []
    for error in exc.errors(include_input=False)[:6]:
        path = ".".join(str(k) if isinstance(k, int) or k in fields else "未知字段" for k in error["loc"])
        messages.append(f"{path} {hints.get(error['type'], error['type'])}")
    return "周目标字段错误：" + "；".join(messages)


def _minutes(clock: str) -> int:
    """把程序给出的当地 HH:MM 换成当天分钟。"""
    return int(clock[:2]) * 60 + int(clock[3:])


def _compact(text: str) -> str:
    """核对摘录时只忽略排版空白和全半角差异，保留数字和限定词。"""
    return re.sub(r"[\s\u200b]+", "", normalize("NFKC", text))


def _check_estimate(estimate: Estimate, payload: dict, *path) -> None:
    """有记录时必须引用真实历史周。没有历史时允许基于档案和原文作条件性判断。"""
    starts = {w["start"] for w in payload.get("weeks", []) if w.get("days_recorded")}
    if (starts or estimate.history_start is not None) and estimate.history_start not in starts:
        raise InvalidOutline.at("个性化估计须引用有记录的历史周起始日", *path, "history_start")


def _check_volume(week: Week, payload: dict, index: int) -> None:
    """只检查总量与已知下限是否相容。未量化的工作、热身和恢复不由程序猜测。"""
    goal = week.total_goal_m
    if not goal:
        return
    _check_estimate(goal, payload, "weeks", index, "total_goal_m")
    allowed = {ref for event in payload["phase"]["events_m"]
               for ref in payload["citations_by_event"].get(str(event), [])}
    if not set(goal.evidence_ids) <= allowed or goal.minimum > goal.maximum:
        raise InvalidOutline("训练总量范围或原文引用无效")
    runs = [t for t in week.targets if t.kind == "run"]
    if not runs or sum(t.minimum for t in runs if t.unit == "m") > goal.maximum:
        raise InvalidOutline("训练总量需要跑步日期，且不能低于已安排工作距离下限")


def _check_support(target: Target, payload: dict) -> None:
    """核对来源范围、主引句和个人参照周。原文含义与取舍由独立模型调用复核。"""
    # 主引用可直接由本批句号编号定位。显式填写了编号时仍检查一致性。
    if not target.evidence_ids or (target.evidence_ids == [target.quote] and "." in target.quote):
        target.evidence_ids = [s["id"] for s in payload["sources"] if target.quote in s.get("passages", {})]
    # 多个合法引用中，句子编号已唯一指定主出处，保留其余引用并核对全部权限。
    refs = target.evidence_ids
    owners = [s["id"] for s in payload["sources"] if s["id"] in refs and target.quote in s.get("passages", {})]
    if len(owners) == 1 and refs[0] != owners[0]:
        refs.insert(0, refs.pop(refs.index(owners[0])))
    allowed = payload["citations_by_event"].get(str(target.event_m), [])
    if not refs or len(set(refs)) != len(refs) or not set(refs) <= set(allowed) & {s["id"] for s in payload["sources"]}:
        message = f"{target.event_m}米目标引用无效或重复，允许编号为{allowed}"
        raise InvalidOutline(message, fields={("evidence_ids",): message, ("quote",): message})
    source = next((s for s in payload["sources"] if s["id"] == refs[0]), None)
    if source and "passages" in source:
        # 编号只能指向本条原文。交付给排课时保留原文，避免下批复用已经失效的句号编号。
        passages = source["passages"]
        excerpt = passages.get(target.quote)
        if excerpt is None:
            message = f"请从{refs[0]}的 passages 中选择完整句子编号填写 quote"
            raise InvalidOutline(message, fields={("quote",): message})
        target.quote = excerpt
    quote = _compact(target.quote)
    if not source or not quote or ("passages" not in source and quote != _compact(source["excerpt"])):
        raise InvalidOutline(f"{refs[0]} 的 quote 须逐字复制连续原文，不截取限定条件")
    # 目标范围由模型综合个人情况提出。课次和定性目标可暂不估量。
    if target.unit in ("sessions", "qualitative"):
        if target.estimate:
            _check_estimate(target.estimate, payload, "estimate")
        return
    if not target.estimate:
        message = "定量目标需在 estimate 说明个人依据、适用条件和选择范围的原因"
        raise InvalidOutline(message, fields={("estimate",): message})
    _check_estimate(target.estimate, payload, "estimate")


def source_checks(targets: list[dict]) -> tuple[list, list]:
    """只核对明确标注的上限，文本含义交给模型对照原文复核。"""
    limits, warnings = [], []
    for target in targets:
        evidence = target["evidence"]
        if target["kind"] == "run" and evidence.get("max_work_m") is not None:
            limits.append(dict(purpose=target["purpose"], dates=target["dates"], source=target["evidence_ids"][0],
                               meters=evidence["max_work_m"], inclusive=evidence["inclusive"]))
        if evidence["kind"] == "example":
            warnings.append(target["purpose"] + "使用课例，需核对适用条件与个人调整依据")
    return limits, warnings


def _mileage(targets: list[Target]) -> dict | None:
    """混有按时长或课次安排的跑步时总距离未知，不能以部分米数冒充总量。"""
    runs = [t for t in targets if t.kind == "run"]
    if not runs or any(t.unit != "m" for t in runs):
        return None
    return dict(minimum=sum(t.minimum for t in runs), maximum=sum(t.maximum for t in runs),
                reason="相加各跑步目标工作米数，排除热身、放松和恢复",
                evidence_ids=sorted({ref for t in runs for ref in t.evidence_ids}))


def _check_target(target: Target, window: dict, payload: dict) -> None:
    """按本阶段项目、候选引用、可练日期和量纲逐项检查。"""
    if target.event_m not in payload["phase"]["events_m"]:
        raise InvalidOutline(f"全部目标含力量只选本段项目 {payload['phase']['events_m']}")
    _check_support(target, payload)
    if len(set(target.dates)) != len(target.dates) or not set(target.dates) <= set(window["slots"]):
        message = f"第{window['week']}周日期须去重，只能从 {sorted(window['slots'])} 选取"
        raise InvalidOutline(message, fields={("dates",): message})
    if target.dose_days is not None and target.dose_days != len(target.dates):
        raise InvalidOutline.at("日期数量必须与原单日剂量次数一致", "dates")
    if any("\x00" in term for term in target.terms):
        raise InvalidOutline.at("检索词不能含空字符", "terms")
    low, high = target.minimum, target.maximum
    if target.unit == "qualitative":
        if low is not None or high is not None:
            raise InvalidOutline("定性目标不能同时提供数值")
        return
    if target.unit == "sessions":
        if (low, high) not in ((None, None), (len(target.dates), len(target.dates))):
            raise InvalidOutline("sessions 按日期数统计，省略上下限")
        # 每个日期计一次，避免用可选课次和确定日期表达互相冲突的安排。
        target.minimum = target.maximum = float(len(target.dates))
        return
    if low is None or high is None or low > high:
        message = "定量目标需要完整且有序的正数上下限"
        keys = ["minimum", "maximum"]
        if low is None or high is None:
            keys = [k for k in keys if getattr(target, k) is None]
        raise InvalidOutline(message, fields={(k,): message for k in keys})
    constraint = target.evidence.per_session
    if constraint:
        days = len(target.dates)
        if constraint.unit != target.unit:
            raise InvalidOutline("分配量与声明适用的单课范围或单位冲突")
        floor, ceiling = constraint.minimum * days, constraint.maximum * days
        if low < floor or high > ceiling:
            # 约束来自已引用的资料，纠错只允许动冲突的个人分配量及对应理由。
            hint = (f"分配量与声明适用的单课范围或单位冲突。{days}日合计须在"
                    f"{floor:g}–{ceiling:g}{target.unit}内，核对原文，不能改动单课限制")
            # 另一端已经落在边界时，单改越界值会强制退化成一个点，须一起核对区间。
            fields = {(key,): hint for key in ("minimum", "maximum")
                      if not floor <= getattr(target, key) <= ceiling or low >= ceiling or high <= floor}
            fields[("estimate", "rationale")] = "按原文和个人记录说明修正后的合计，缺依据返回 gaps"
            raise InvalidOutline(hint, fields=fields)
    if target.unit == "m":
        limits, _ = source_checks([target.model_dump()])
        for limit in limits:
            # 即使平均分配都无法满足单课上限时立即退回。实际各课仍需排课后逐一检查。
            bound = limit["meters"] * len(target.dates)
            if high > bound or (high == bound and not limit["inclusive"]):
                hint = f"工作米数合计必须{'不超过' if limit['inclusive'] else '严格小于'}{bound:g}米；核对原文与个人依据"
                keys = ["maximum", "estimate"] + (["minimum"] if low >= bound else [])
                raise InvalidOutline(hint, fields={(key,): hint for key in keys})
    if target.kind == "run" and target.unit in ("sets", "reps"):
        raise InvalidOutline("跑步目标请使用工作米数、分钟或课次")
    if target.unit in ("sets", "reps"):
        if not low.is_integer() or not high.is_integer():
            raise InvalidOutline("组数、次数和课次必须为整数")
        if low < len(target.dates):
            raise InvalidOutline("目标数量与所选日期或一日两练限制冲突")


def _occupied_dates(payload: dict) -> set[str]:
    """比赛和已排重点课共用一份日历，候选与最终校验使用相同边界。"""
    races = {e["local_date"] for e in payload["task"].get("entries", []) if "local_date" in e}
    previous = {day for w in payload.get("previous_targets", []) for t in w["targets"]
                if t.get("effort") == "hard" for day in t["dates"]}
    return previous | races


def _check_recovery(weeks: list, payload: dict) -> None:
    """审查跨批和跨阶段的相邻重点日。固定比赛不可移动，只退回冲突的新增训练。"""
    occupied = _occupied_dates(payload)
    # 同日混合训练的多个重点目的只占一个重点日，跨日仍核对相邻刺激。
    planned = set()
    for week in weeks:
        for target in week["targets"]:
            if target["effort"] != "hard":
                continue
            for day in target["dates"]:
                if day in planned:
                    continue
                planned.add(day)
                current = date.fromisoformat(day)
                near = {(current + timedelta(days=n)).isoformat() for n in (-1, 0, 1)}
                if near & occupied:
                    raise DateConflict(f"{day} 与 {sorted(near & occupied)} 的重点课或比赛过近，请错开重点日")
                occupied.add(day)


def purpose_loads(segments: list[dict]) -> dict:
    """合并一周各阶段的同类目标。单位、项目或强度不同则分列，定性目标不填零。"""
    groups = {}
    dates = {key: set() for key in ("easy", "moderate", "hard")}
    known = [0, 0]
    missing = []
    for segment in segments:
        for target in segment["targets"]:
            fields = {k: target[k] for k in ("event_m", "kind", "purpose", "effort", "unit")}
            row = groups.setdefault(tuple(fields.values()), dict(fields, dates=[], evidence_ids=[], phases=[]))
            row["dates"] = sorted(set(row["dates"]).union(target["dates"]))
            if segment["phase_id"] not in row["phases"]:
                row["phases"].append(segment["phase_id"])
            row["evidence_ids"].extend(target["evidence_ids"])
            dates[target["effort"]].update(target["dates"])
            if target["unit"] != "qualitative":
                for key in ("minimum", "maximum"):
                    row[key] = round(row.get(key, 0) + target[key], 3)
            if target["kind"] == "run":
                if target["unit"] == "m":
                    known[0] += target["minimum"]
                    known[1] += target["maximum"]
                else:
                    missing.append(dict(purpose=target["purpose"], dates=target["dates"], unit=target["unit"]))
    # 每个训练日只按当天最高刺激计一次。比赛另列，不能与训练重复计数。
    dates["moderate"] -= dates["hard"]
    dates["easy"] -= dates["hard"] | dates["moderate"]
    return dict(by_purpose=list(groups.values()), effort_dates={k: sorted(v) for k, v in dates.items()},
                known_work_m=[round(n, 3) for n in known] if known[0] else None, unmeasured_runs=missing)


def _check_minutes(week: Week, window: dict, task: dict) -> None:
    """检查多个目的是否争用同一时段。最多七天，逐个日期组合检查必须在这些天内完成的分钟数。"""
    timed = [t for t in week.targets if t.unit == "min"]
    if not timed:
        return
    double = task["availability"].get("allow_double", False)
    minutes = {}
    for day in {d for t in timed for d in t.dates}:
        spans = sorted((_minutes(b) - _minutes(a) for a, b in window["slots"][day]), reverse=True)
        minutes[day] = sum(spans[:2 if double else 1])
    for count in range(1, len(minutes) + 1):
        for days in combinations(minutes, count):
            available = sum(minutes[d] for d in days)
            fixed = [t for t in timed if set(t.dates).issubset(days)]
            if sum(t.minimum for t in fixed) > available or any(t.maximum > available for t in fixed):
                raise InvalidOutline(f"{days} 计时目标超过可用时间 {available} 分钟，请重新分配")


def remaining_goal(goal: dict, targets: list[dict]) -> dict:
    """同一天多个训练目的按日去重。只扣已知工作跑下限，剩余额度还需覆盖热身等。"""
    days = {key: set() for key in ("training_days", "running_days", "hard_days", "strength_days")}
    minimum = 0
    for target in targets:
        dates = target["dates"]
        days["training_days"].update(dates)
        if target["effort"] == "hard":
            days["hard_days"].update(dates)
        if target["kind"] == "run":
            days["running_days"].update(dates)
            if target["unit"] == "m":
                minimum += target["minimum"]
        elif target["kind"] == "strength":
            days["strength_days"].update(dates)
    remaining = {key: goal[key] - len(value) for key, value in days.items()}
    if goal["total_goal_m"] and minimum > goal["total_goal_m"]["maximum"]:
        raise InvalidOutline("工作跑下限已超过整周总跑量上限")
    return remaining


def _distance_range(week, goal, index):
    """按段累加至整周。只要求存在可行交集，最终实际课表仍须完全落入周范围。"""
    volume = goal.get("total_goal_m")
    if not volume or "prior_m" not in goal:
        return None
    runs = [t for t in week.targets if t.kind == "run"]
    plan = week.distance_plan
    extra = 0
    if runs and not plan:
        raise InvalidOutline.at("按本段合计米数补充 distance_plan，含 warmup_m、cooldown_m、recovery_m、"
                                "other_work_m 和文字 basis。未安排填0，不能靠附加跑凑总量。",
                                "weeks", index, "distance_plan")
    if plan:
        if bool(plan.other_work_m) != any(t.unit != "m" for t in runs) or not runs:
            raise InvalidOutline.at("仅非米制跑步目标需要估算 other_work_m，米制工作段不能重复计入。",
                                    "weeks", index, "distance_plan")
        extra = plan.warmup_m + plan.cooldown_m + plan.recovery_m + plan.other_work_m
    bounds = [extra + sum(getattr(t, key) for t in runs if t.unit == "m")
              for key in ("minimum", "maximum")]
    low, high = [a+b for a, b in zip(goal["prior_m"], bounds, strict=True)]
    # 后段没有跑步日时，即使还有力量课，也不能留给后段补跑量。
    all_targets = goal["prior"] + [t.model_dump() for t in week.targets]
    left = remaining_goal(dict(goal, total_goal_m=None), all_targets)
    final = not goal["later_days"] or min(left["running_days"], left["training_days"]) <= 0
    if low > volume["maximum"] or (final and high < volume["minimum"]):
        message = (f"本周预计{low:g}–{high:g}米，整周目标{volume['minimum']:g}–{volume['maximum']:g}米。"
                   "结合原文和个人参照调整本段正式跑量与推导，禁止增加热身、恢复、放松来凑数。无依据返回 gaps。")
        # 只有完成了所有跑步段的整周才允许回到周目标。不能由模型任意抬高原上限。
        alternative = dict(minimum=low, maximum=high) if final and 0 < low <= high < volume["minimum"] else None
        fields = {}
        # 保留强度课和其他目标，优先核对覆盖日期最多的轻松跑。只提供数学边界，
        # 不能把差额当作训练依据，也不能迫使模型突破个人能力或原文限制。
        candidates = [(i, t) for i, t in enumerate(week.targets)
                      if t.kind == "run" and t.unit == "m" and t.effort == "easy" and "恢复" not in t.purpose]
        for i, target in sorted(candidates, key=lambda pair: -len(pair[1].dates)):
            other_low, other_high = low - target.minimum, high - target.maximum
            floor = max(0, volume["minimum"] - other_high) if final else 0
            ceiling = volume["maximum"] - other_low
            if limit := target.evidence.per_session:
                floor = max(floor, limit.minimum * len(target.dates))
                ceiling = min(ceiling, limit.maximum * len(target.dates))
            if ceiling <= 0 or floor > ceiling:
                continue
            hint = (f"{message} 其余合计{other_low:g}–{other_high:g}米，此项{len(target.dates)}天合计"
                    f"可行区间[{floor:g},{ceiling:g}]米。minimum、maximum 同时选在此区间内。"
                    "核对平均每课距离与个人经历，确无依据只返回 gaps，禁止机械取差值。")
            for key in ("minimum", "maximum", "estimate"):
                fields[("weeks", index, "targets", i, key)] = hint
            raise MileageConflict(message, fields, len(target.dates), floor, ceiling, alternative)
        raise VolumeConflict(message, alternative)
    return bounds


def checked_weekly(reply: dict, payload: dict, *, dates_only=False) -> dict:
    """dates_only 只用于枚举日历候选，选定后必须重新执行包含整周跑量的完整校验。"""
    # 单批对应一个已知日历段。只补齐省略的元数据，主动填写的错误日期仍由下方拒绝。
    rows = reply.get("weeks")
    if rows and isinstance(rows, list) and len(rows) == len(payload.get("windows", [])):
        # 仅接受明确写在每段的空清单。不能把缺失或非空的风险说明当成无问题。
        if reply.get("status") == "draft" and "gaps" not in reply and all(
                isinstance(row, dict) and row.get("gaps") == [] for row in rows):
            reply = dict(reply, gaps=[])
        normalized = []
        for row, window in zip(rows, payload["windows"], strict=True):
            if isinstance(row, dict):
                row = {**{k: window[k] for k in ("week", "start", "end")}, **row}
                if row.get("gaps") == []:
                    row.pop("gaps")
                if row.get("rest_reason") == "":
                    row.pop("rest_reason")
            normalized.append(row)
        reply = dict(reply, weeks=normalized)
    try:
        result = Reply.model_validate(reply)
    except ValidationError as exc:
        raise InvalidOutline.schema(_field_errors(exc), exc) from None
    if result.status == "insufficient":
        if result.weeks or not result.gaps:
            raise InvalidOutline("依据不足时 weeks 为空，gaps 必须列明原因")
        return result.model_dump()
    windows = payload["windows"]
    if len(result.weeks) != len(windows):
        raise InvalidOutline("周目标须覆盖本批所有日期段，草稿的 gaps 必须为空")
    for wi, (week, window) in enumerate(zip(result.weeks, windows, strict=True)):
        if (week.week, week.start, week.end) != (window["week"], window["start"], window["end"]):
            message = f"请逐字复制第{window['week']}周日期 {window['start']} 至 {window['end']}"
            raise InvalidOutline(message, fields={("weeks", wi, k): message for k in ("week", "start", "end")
                                                  if getattr(week, k) != window[k]})
        if not week.targets and not week.rest_reason:
            raise InvalidOutline.at("整段休息时须说明原因", "weeks", wi, "rest_reason")
        if week.targets and week.rest_reason:
            raise InvalidOutline.at("有训练时 rest_reason 填 null，恢复安排写入 recovery", "weeks", wi, "rest_reason")
        days, seen = set(), set()
        errors = ["草稿 gaps 必须为空，非阻塞说明写进 progression"] if result.gaps else []
        fields = {}
        for ti, target in enumerate(week.targets):
            key = (target.event_m, target.kind, target.purpose)
            # 异日同目的可能有不同单课范围与出处，保留各自目标，周汇总再按单位合计。
            entries = {(key, day) for day in target.dates}
            if entries & seen:
                errors.append(f"{target.purpose} 同一项目、类别与目的在同日请合并为一个目标")
            seen.update(entries)
            days.update(target.dates)
            try:
                _check_target(target, window, payload)
            except InvalidOutline as exc:
                for path, hint in exc.fields.items():
                    fields[("weeks", wi, "targets", ti, *path)] = hint
                errors.append(f"{target.event_m}米{target.purpose} {target.quote[:16]}：{exc}")
        # 同一次反馈列全日期差额，避免修正一项后才发现另一项。数值无效时只统计日期。
        if payload.get("overall_goals"):
            goal = next(g for g in payload["overall_goals"] if g["week"] == week.week)
            date_only = not errors and len(result.weeks) == 1 and bool(week.targets)
            counts = remaining_goal(dict(goal, total_goal_m=None) if errors else goal, goal["prior"] + [t.model_dump() for t in week.targets])
            for field, count in counts.items():
                if not 0 <= count <= goal["later_days"]:
                    errors.append(f"{field} 实排{goal[field]-count}，整周需{goal[field]}，后段仅余{goal['later_days']}天")
                    if field == "hard_days" and count > goal["later_days"]:
                        errors.append("在有资料依据的前提下重新规划重点刺激及日期，不得直接改轻松课标签")
                    if field == "training_days" and count < 0 and goal["running_days"] == goal["training_days"]:
                        errors.append("所有力量与体能都须与跑步同日，不要另占日期")
            if errors and date_only:
                raise DateConflict("分配后剩余天数错误：" + "；".join(errors))
        if errors and fields and all(path[-1] == "dates" for path in fields) and payload.get("overall_goals") and len(result.weeks) == 1:
            raise DateConflict("；".join(errors))
        if errors:
            raise InvalidOutline("分配后剩余天数或目标错误：" + "；".join(errors), fields=fields)
        _check_minutes(week, window, payload["task"])
        if payload.get("overall_goals"):
            if week.total_goal_m is not None:
                raise InvalidOutline("整周目标已确定，目的分配不能重设总跑量")
            goal = next(g for g in payload["overall_goals"] if g["week"] == week.week)
            left = remaining_goal(goal, goal["prior"] + [t.model_dump() for t in week.targets])
            if "hard_dates" in window:
                hard = {d for t in week.targets if t.effort == "hard" for d in t.dates}
                if not hard.issubset(window["hard_dates"]):
                    raise DateConflict(f"第{week.week}周重点训练只能选 {window['hard_dates']}，须为比赛或下周留出间隔")
                # 只验可行性，不提前把后段的训练日期写死。
                later = capacity({ordinal(d) for d in window["later_hard_dates"]}, {ordinal(d) for d in hard})
                if left["hard_days"] > len(later):
                    raise DateConflict("后段已无法容纳剩余重点日，请提前安排或错开本段重点日")
            # 本段不能用光后续必要的训练日，最后一个可练段负责完成所有剩余天数。
            if min(left.values()) < 0 or max(left.values()) > min(left["training_days"], goal["later_days"]):
                raise DateConflict(f"第{week.week}周分配后剩余 {left}，后段可用 {goal['later_days']} 天，请按 remaining 分配")
        else:
            _check_volume(week, payload, wi)
        if len(days) > window["remaining_days"]:
            raise InvalidOutline("训练天数超过本周剩余上限")
    output = result.model_dump(exclude_none=True)
    for item, week in zip(output["weeks"], result.weeks, strict=True):
        if "total_goal_m" in item:
            item["total_goal_m"]["review"] = "规划估计，待实际课表复算"
        for target in item["targets"]:
            if "estimate" in target:
                # 把选中周同目的实际工作量与估计并列，缺少同类经历不编造历史。
                estimate = target["estimate"]
                baseline = next((w for w in payload.get("weeks", []) if w.get("start") == estimate.get("history_start")
                                 and estimate.get("history_start")), None)
                estimate["observed"] = {k: baseline[k] for k in ("start", "days_recorded", "running_volume",
                    "measured_work", "inferred_key_sessions", "confirmed_groups") if k in baseline} if baseline else None
                estimate["review"] = "个人推导范围，需结合原文和记录复核"
        mileage = _mileage(week.targets)
        if mileage:
            item["running_m"] = mileage
    _check_recovery(output["weeks"], payload)
    # 日数变更影响每次剂量。只在日历可行后计算，候选不作交付，选中后必须完整验证。
    if payload.get("overall_goals") and not dates_only:
        for wi, week in enumerate(result.weeks):
            goal = next(g for g in payload["overall_goals"] if g["week"] == week.week)
            bounds = _distance_range(week, goal, wi)
            if bounds is not None:
                output["weeks"][wi]["planned_m"] = bounds
    return output
