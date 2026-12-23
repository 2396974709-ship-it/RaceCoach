"""核对模型选择的原始分圈和提纲引用，数量均由本机重算，不根据配速替模型分类。"""

import re
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from racecoach.domain.plan_facts import checked_notes, contradiction, phase_error
from racecoach.domain.knowledge import EVENT_GROUPS, MAX_QUERIES


class InvalidOutline(ValueError):
    """校验失败。fields 只记录程序能准确定位的字段，空字典表示跨项错误。"""

    def __init__(self, message: str, *, fields: dict | None = None):
        """键是从回复根节点开始的字段名和数组下标，值是修正要求。"""
        super().__init__(message)
        self.fields = fields or {}

    @classmethod
    def at(cls, message: str, *path):
        """为单个业务错误记录相对路径，外层校验器负责补齐所在周或课次。"""
        return cls(message, fields={path: message})

    def under(self, *prefix):
        """将相对位置还原到原稿，不把跨项错误误标为仅一堂课的问题。"""
        return InvalidOutline(str(self), fields={prefix + path: hint for path, hint in self.fields.items()})

    @classmethod
    def schema(cls, message: str, error: ValidationError, prefix: tuple = ()):
        """保留全部结构化错误位置。按原始字段路径定位，不解析中文报错文本。"""
        fields = {}
        for issue in error.errors(include_input=False, include_url=False):
            path = prefix + issue["loc"]
            # Pydantic 为带类型标记的联合类型插入分支名，原始 JSON 没有这一层。
            if path[:1] == ("sessions",):
                if path[2:3] in (("training",), ("rest",)):
                    path = path[:2] + path[3:]
                if path[2:3] == ("blocks",) and path[4:5] in (
                        ("running",), ("strength",), ("technique",), ("conditioning",)):
                    path = path[:4] + path[5:]
                # 单项和组合恢复共享一个 JSON 字段。分支名称不是可修改路径，
                # 直接请求完整的单次恢复，防止模型纠错时写出不存在的内部字段。
                if path[4:5] in (("between_reps",), ("between_sets",), ("after_block",)):
                    fields[path[:5]] = "按原文给出单次恢复对象或 steps 数组对象，说明方式与结束条件"
                    continue
                if path[2:3] == ("examples",) and len(path) >= 4:
                    fields[path[:4]] = "按原文返回完整原例数组或文字说明，不能用个人处方填充原例"
                    continue
            if issue["type"] in {"union_tag_invalid", "union_tag_not_found"} and path[:1] == ("sessions",):
                # 缺少判别字段时，校验库只报告了整个对象的位置。
                if len(path) == 2:
                    path += ("kind",)
                elif len(path) == 4 and path[2] == "blocks":
                    path += ("type",)
            if issue["type"] == "rest_mismatch":
                for key in issue["ctx"]["keys"]:
                    fields[path + (key,)] = ("按原组数填写休息秒数，单组填 null" if key == "rest_s"
                                             else "按原组次填写恢复对象，不需要时填 null")
            else:
                fields[path] = issue["type"] + ": " + issue["msg"]
        return cls(message, fields=fields)


class _Key(BaseModel):
    """活动编号只在当前批次有效，圈号为从 1 起算的闭区间。"""

    model_config = ConfigDict(strict=True)
    id: str
    scheme: str | None
    segments: list[list] = Field(default_factory=list)
    repeat: list[list] | None = None



class _Recent(BaseModel):
    """只采纳可核对的结构，主观强度和目的始终重新取本人记录。"""

    key: list[_Key]
    gaps: list[str]


class _Request(BaseModel):
    """下阶段检索词遵守现有 MySQL 检索接口的数量和长度限制。"""

    model_config = ConfigDict(strict=True)
    event_m: int
    question: str = Field(min_length=1)
    terms: list[str] = Field(min_length=1, max_length=MAX_QUERIES)


def checked_requests(reply: dict, payload: dict) -> list[tuple[list[str], list[int]]]:
    """逐条保留可用搜索词。这里仅提供检索建议，空列表由下一步的基础查询接管。"""
    questions = []
    requests = reply.get("requests")
    for row in requests if isinstance(requests, list) else ():
        if not isinstance(row, dict) or not isinstance(row.get("terms"), list):
            continue
        event = row.get("event_m")
        if type(event) is not int or event not in payload["task"]["events_m"]:
            continue
        terms = list(dict.fromkeys(t.strip() for t in row["terms"]
                                   if isinstance(t, str) and 0 < len(t.strip()) <= 200 and "\x00" not in t))
        query = (terms[:MAX_QUERIES], [event])
        if terms and query not in questions:
            questions.append(query)
        if len(questions) == MAX_QUERIES:
            break
    return questions


def _phase_queries(row, events, entries):
    """保留有效课例线索。缺少查询时，周规划仍会独立检索阶段和负荷资料。"""
    requests = row.get("requests")
    result = []
    for raw in requests if isinstance(requests, list) else ():
        try:
            query = _Request.model_validate(raw)
        except ValidationError:
            continue
        if query.event_m not in events or not query.question.strip() or phase_error(
                query.question, entries, _day(row.get("start")), _day(row.get("end"))):
            continue
        if any(not t.strip() or len(t) > 200 or "\x00" in t or phase_error(t, entries, None, None) for t in query.terms):
            continue
        result.append(query.model_dump())
        if len(result) == MAX_QUERIES:
            break
    return result


class _Phase(BaseModel):
    """一段连续日历，分别关联活动与知识片段。"""

    model_config = ConfigDict(strict=True, str_strip_whitespace=True, extra="forbid")
    id: str = Field(min_length=1)
    start: str
    end: str
    events_m: list[int] = Field(min_length=1)
    objective: str = Field(min_length=1)
    selection_reason: str = Field(min_length=1)
    duration_reason: str = Field(min_length=1)
    transition_criteria: str = Field(min_length=1)
    load_strategy: str | None
    activity_ids: list[str]
    evidence_ids: list[str]
    requests: list[_Request]


class _Outline(BaseModel):
    """即使资料充分也只允许返回草稿，模型没有启用权限。"""

    status: Literal["draft", "insufficient"]
    phases: list[_Phase]
    gaps: list[str]


def _sum(laps: list, index: int) -> float | None:
    """分段中任一圈缺失时总量未知，避免低估距离或时间。"""
    if any(lap[index] is None for lap in laps):
        return None
    return round(sum(lap[index] for lap in laps), 3)


def _expand(pattern: list[list], size: int) -> list[list]:
    """只展开模型明确指定的整套重复结构，末次可缺整段恢复。禁止截断工作段。"""
    if (not pattern or len(pattern) > size or any(len(pair) != 2 or type(pair[1]) is not int
            or pair[1] <= 0 or pair[0] not in ("work", "recovery") for pair in pattern)
            or pattern[0][0] != "work" or sum(pair[1] for pair in pattern) > size):
        raise InvalidOutline("重复结构需要从工作段开始，每段圈数为正整数")
    segments, first = [], 1
    while first <= size:
        for i, (role, count) in enumerate(pattern):
            if first == size+1 and role == "recovery" and i == len(pattern)-1:
                return segments
            last = first + count - 1
            if last > size:
                raise InvalidOutline("重复结构无法覆盖末段，请逐段核对")
            segments.append([role, first, last])
            first = last + 1
    return segments


def _check_pattern(segments: list[dict]) -> None:
    """仅检查重复模板内部的反例，不按速度阈值划分工作圈，也不推断训练方法。"""
    for left, middle, right in zip(segments, segments[1:], segments[2:]):
        if (left["role"], middle["role"], right["role"]) != ("work", "recovery", "work"):
            continue
        group = (left, middle, right)
        if all(s["seconds"] and s["distance_m"] is not None for s in group):
            before, rest, after = (s["distance_m"] / s["seconds"] for s in group)
            if rest >= max(before, after) and rest > min(before, after):
                raise InvalidOutline(f"第{middle['first']}圈起的恢复段快于相邻工作段且不慢于另一侧，请复查途中分圈")


def _segments(item: _Key, activity: dict) -> list[dict]:
    """严格核对分圈方案、首尾顺序和覆盖，逐段合计米数与秒数。"""
    if item.scheme is None and not item.segments and item.repeat is None:
        return []
    scheme = next((s for s in activity.get("schemes", []) if s["id"] == item.scheme), None)
    if scheme is None:
        raise InvalidOutline("选中的分圈方案不属于本次活动")
    laps, cursor, result = scheme["laps"], 1, []
    if item.repeat is not None and item.segments:
        raise InvalidOutline("重复结构和逐段标记只能选择一种")
    ranges = _expand(item.repeat, len(laps)) if item.repeat is not None else item.segments
    for segment in ranges:
        if len(segment) != 3:
            raise InvalidOutline("每段需用途、首圈、末圈")
        role, first, last = segment
        if (role not in ("work", "recovery", "unknown", "warmup", "cooldown")
                or type(first) is not int or type(last) is not int
                or first != cursor or not first <= last <= len(laps)):
            raise InvalidOutline("分圈有遗漏、重复或越界")
        selected = laps[first-1:last]
        for lap in selected:
            known = scheme.get("device_phases", {}).get(str(lap[0]))
            if known and known != role:
                raise InvalidOutline("用途与设备已明确标注的分段冲突")
        result.append({"role": role, "first": first, "last": last,
                       "distance_m": _sum(selected, 1), "seconds": _sum(selected, 2)})
        cursor = last + 1
    if cursor != len(laps)+1:
        raise InvalidOutline("所选方案没有覆盖全部圈号")
    return result


def checked_recent(reply: dict, batch: list[dict]) -> dict:
    """丢弃无法核实的模型自报数字。保留推断标记、活动日期、分圈明细和实测依据。"""
    try:
        parsed = _Recent.model_validate(reply.get("recent_training"))
    except ValidationError:
        raise InvalidOutline("缺少完整的 recent_training.key 或 gaps") from None
    available = {a["id"]: a for a in batch}
    checked = []
    for item in parsed.key:
        activity = available.pop(item.id, None)
        if not activity or activity.get("needs_review"):
            raise InvalidOutline("引用活动已过期、重复或不在本批次")
        result = {k: v for k, v in activity.items() if k != "schemes"}
        segments = _segments(item, activity)
        if segments:
            if item.repeat:
                _check_pattern(segments)
            work = [s for s in segments if s["role"] == "work"]
            # 未标用途的圈可能也有训练或恢复，不能把没有识别出来解释成零趟。
            count = sum(s["role"] == "recovery" for s in segments)
            result.update(basis="inferred", scheme=item.scheme, segments=segments,
                          work_count=len(work) or None, recovery_count=count or None)
        else:
            result["basis"] = "confirmed" if activity.get("confirmed") else "unknown"
        # 精确数量只来自圈号或本人记录。模型的结构描述可能与它列出的段数冲突。
        checked.append(result)
    return {"key": checked, "gaps": parsed.gaps}


def citation_error(refs, allowed, required=()):
    """汇总同一字段全部错引、缺少覆盖的项目及允许编号。allowed 按原文列出适用项目。"""
    invalid = list(dict.fromkeys(key for key in refs if key not in allowed))
    missing = set(required).difference(*(allowed[key] for key in refs if key in allowed))
    if refs and not invalid and not missing:
        return None
    errors = ["不可引用 " + "、".join(invalid)] if invalid else []
    if not refs:
        errors.append("缺少资料编号")
    if missing:
        errors.append(f"未覆盖项目 {sorted(missing)}")
    errors.append(f"可选资料编号 {list(allowed)}，无适用原文请报告缺口")
    return "；".join(errors)


def source_events(source: dict, events: list[int]) -> list[int]:
    """按库内登记范围计算本次可引用项目，未知范围不自动扩展。"""
    scope = source["scope"]
    allowed = source["applicable_events"] if scope == "event" else EVENT_GROUPS.get(scope, ())
    return [event for event in events if scope == "general" or event in allowed]


def checked_structure(reply: dict, payload: dict, *, verified: dict | None = None, strict: bool = False) -> dict:
    """逐课复算，未识别或有冲突的活动显式降级为未知。"""
    raw = reply.get("recent_training")
    items = raw.get("key") if isinstance(raw, dict) else None
    expected = {a["id"] for a in payload["activities"]}
    by_id = {}
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or item["id"] not in expected:
            continue
        # 同一活动出现两次时无法确定采用哪份分圈，其他课仍独立复算。
        key = item["id"]
        by_id[key] = item if key not in by_id else None
    # 缺口由核对结果生成，模型自由文字不作为训练事实。
    recent = {"key": [], "gaps": []}
    # 单课的圈序无效时只保留设备总量，决不把不完整的圈序当成已确认结构。
    conflicts = []
    verified = verified if verified is not None else {}
    for activity in payload["activities"]:
        key = activity["id"]
        # 纠正另一个活动时模型可能只返回局部结果。已核对的按活动编号复用。
        if key in verified:
            recent["key"].append(verified[key])
            continue
        try:
            part = checked_recent({"recent_training": {"key": [by_id.get(key)], "gaps": []}}, [activity])
            recent["key"].extend(part["key"])
            if part["key"][0]["basis"] == "unknown":
                recent["gaps"].append(f"{key} 仅采用活动总量，分段未知。")
            else:
                verified[key] = part["key"][0]
        except InvalidOutline as error:
            conflicts.append(f"{key} 的训练结构未知，{error}")
            recent["key"].append({**{k: v for k, v in activity.items() if k != "schemes"}, "basis": "unknown"})
    if conflicts and strict:
        raise InvalidOutline("；".join(conflicts[:3]) + "。无法确定时用 scheme:null，segments:[]")
    recent["gaps"].extend(conflicts)
    return recent


def _day(value):
    """只接受标准本地日期。无法解析时仍可检查其他独立字段。"""
    if isinstance(value, str):
        try:
            day = date.fromisoformat(value)
            if day.isoformat() == value:
                return day
        except ValueError:
            pass
    return None


def outline_calendar(reply, task):
    """复制阶段后固定赛历终点。仅一侧缺日期时由相邻边界推导，两侧冲突留给模型。"""
    phases = reply.get("phases")
    if not isinstance(phases, list) or not phases or not all(isinstance(p, dict) for p in phases):
        return reply
    rows = [dict(p) for p in phases]
    rows[-1]["end"] = task["last_date"]
    for left, right in zip(rows, rows[1:]):
        end, start = _day(left.get("end")), _day(right.get("start"))
        if not end and start and start > date.min:
            left["end"] = (start - timedelta(days=1)).isoformat()
        elif not start and end and end < date.max:
            right["start"] = (end + timedelta(days=1)).isoformat()
    for row in rows:
        start, end = _day(row.get("start")), _day(row.get("end"))
        reason = row.get("duration_reason")
        if start and end and start <= end and isinstance(reason, str):
            # 旧稿可能以“本段约三周”开头。仅更新独立的概数，保留原文规定的周期和训练判断。
            row["duration_reason"] = re.sub(
                r"^本(?:阶段|段)\s*约\s*[零一二两三四五六七八九十百\d]+\s*(?:周|天)(?=[，。；,]|$)",
                f"本段共{(end - start).days + 1}天", reason)
        events = row.get("events_m")
        scope = events if isinstance(events, list) else []
        row["requests"] = _phase_queries(row, scope, task["entries"])
    return dict(reply, phases=rows)


def _check_calendar(rows, task, issues):
    """逐段收集日历冲突。相邻日期都明确但不连续时，给出两个边界供一起判断。"""
    first = min(r["local_date"] for r in task["entries"])
    previous = None
    for i, row in enumerate(rows):
        start, end = _day(row.get("start")), _day(row.get("end"))
        for field, value in (("start", start), ("end", end)):
            if not value or not task["earliest"] <= value.isoformat() <= task["last_date"]:
                issues["phases", i, field] = f"填写 {task['earliest']} 至 {task['last_date']} 内的 YYYY-MM-DD 日期"
        if start and i == 0 and start.isoformat() > first:
            issues["phases", i, "start"] = f"开练日期不可晚于首赛 {first}"
        if start and end and start > end:
            issues["phases", i, "start"] = f"阶段起点不能晚于终点 {end}"
        if start and previous and (start - previous).days != 1:
            hint = f"上段末日 {previous} 与下段首日 {start} 必须相差一天，保留合理一侧，另一侧调整"
            for key in (("phases", i-1, "end"), ("phases", i, "start")):
                issues[key] = (issues.get(key, "") + " " + hint).strip()
        previous = end


def _check_scope(row, index, task, sources, issues):
    """按有效日期确定还可备战的项目和本段必含的比赛，再核对原文覆盖。"""
    start, end = _day(row.get("start")), _day(row.get("end"))
    upcoming = {r["event_m"] for r in task["entries"] if not start or r["local_date"] >= start.isoformat()}
    required = {r["event_m"] for r in task["entries"]
                if start and end and start.isoformat() <= r["local_date"] <= end.isoformat()}
    path = ("phases", index, "events_m")
    events = set(row["events_m"]) if path not in issues else set()
    if not events or not events <= upcoming or not required <= events:
        issues[path] = (f"{row.get('id', index+1)} 备战项目须非空，限 {sorted(upcoming)}，"
                        f"本段必须包含 {sorted(required)}，已完赛且不再参赛的项目仅作背景")
    # 原项目有误时仍能核对不存在的编号及已明确的必选项目，不要求为错误项目补资料。
    needed = (events & upcoming) | required
    available = needed if path not in issues else upcoming
    candidates = {s["id"]: matches for s in sources if (matches := source_events(s, sorted(available)))}
    refs = ("phases", index, "evidence_ids")
    if refs not in issues:
        if error := citation_error(row["evidence_ids"], candidates, needed):
            issues[refs] = f"阶段引用不适用于该阶段或不足，{error}"


def checked_outline(reply: dict, task: dict, recent: dict, sources: list[dict]) -> dict:
    """集中检查字段、时间、赛历、训练事实和资料。只有结构无法定位时才退回整份。"""
    if not task["entries"] or task["last_date"] != max(r["local_date"] for r in task["entries"]):
        raise ValueError("比赛终点与登记赛历不一致，请刷新比赛目标。")
    draft = outline_calendar(reply, task)
    rows = draft.get("phases")
    if draft.get("status") == "insufficient":
        gaps = draft.get("gaps")
        if isinstance(gaps, list) and gaps and all(isinstance(g, str) and g.strip() for g in gaps):
            return dict(status="insufficient", phases=[], gaps=checked_notes(gaps, task["entries"]))
        raise InvalidOutline("请说明缺少的阶段依据")
    if (draft.get("status") != "draft" or not isinstance(rows, list) or not rows
            or not all(isinstance(row, dict) for row in rows)):
        raise InvalidOutline("需提供完整阶段或说明具体缺项")
    issues = {}
    try:
        plan = _Outline.model_validate(draft)
    except ValidationError as exc:
        # 列表元素出错时只修该字段，避免同时修父数组和其下标造成覆盖。
        for error in exc.errors(include_input=False, include_url=False):
            path = error["loc"][:3]
            if len(path) != 3 or path[0] != "phases":
                raise InvalidOutline("提纲顶层字段格式错误，请按约定返回阶段和缺口") from None
            issues[path] = f"{error['type']}: {error['msg']}"
    _check_calendar(rows, task, issues)
    activities = {a["id"] for a in recent["key"]}
    seen = set()
    for i, row in enumerate(rows):
        path = ("phases", i)
        if path + ("id",) not in issues:
            key = row["id"].strip()
            if key in seen:
                issues[path + ("id",)] = f"阶段编号 {key} 重复，请使用唯一编号"
            seen.add(key)
        if path + ("activity_ids",) not in issues and not set(row["activity_ids"]) <= activities:
            issues[path + ("activity_ids",)] = f"提纲使用了本次输入以外的编号，可选 {sorted(activities)}"
        if not isinstance(row.get("load_strategy"), str) or not row["load_strategy"].strip():
            issues[path + ("load_strategy",)] = "请给出本阶段负荷方向"
        for field in ("objective", "selection_reason", "duration_reason", "transition_criteria", "load_strategy"):
            if error := phase_error(row.get(field), task["entries"], _day(row.get("start")), _day(row.get("end"))):
                issues[path + (field,)] = error
        _check_scope(row, i, task, sources, issues)
    if issues:
        raise InvalidOutline("；".join(dict.fromkeys(issues.values())), fields=issues)
    plan.gaps = checked_notes(plan.gaps, task["entries"])
    return plan.model_dump()


class _Finding(BaseModel):
    """一项准备判断，个人活动和资料分别引用。"""

    model_config = ConfigDict(strict=True, str_strip_whitespace=True)
    event_m: int | None
    area: str = Field(min_length=1)
    finding: Literal["已具备", "部分具备", "尚需发展", "无法判断"]
    reason: str = Field(min_length=1)
    action: str = Field(min_length=1)
    activity_ids: list[str]
    evidence_ids: list[str]
    # 只给有证据的单堂课标主目的与强度，缺少依据时保持未知。
    training_purpose: str | None = Field(default=None, min_length=1, max_length=40)
    high_intensity: bool | None = None


def checked_selection(reply: dict, payload: dict) -> tuple:
    """按模型选择顺序去重，只接受当前允许的活动，选课失败时仍可使用周汇总。"""
    ids = reply.get("ids")
    allowed = {a["id"] for a in payload["activities"] if not a.get("needs_review")}
    selected = dict.fromkeys(i for i in ids if isinstance(i, str) and i in allowed) if isinstance(ids, list) else {}
    return list(selected)[:12], checked_requests(reply, payload)


def _check_finding(item, payload):
    """核对单条判断。返回字段错误和正文提及的资料，背景资料不得替代证据。"""
    errors = {}
    candidates = {}
    for source in payload["sources"]:
        scope = source.get("scope")
        if scope == "general" or (scope and item.event_m is not None and source_events(source, [item.event_m])):
            candidates[source["id"]] = []
    mentions = []
    for field in ("reason", "action"):
        text = getattr(item, field)
        if error := contradiction(text, payload.get("task", {}).get("entries", [])):
            errors[field] = error
        refs = re.findall(r"(?<![A-Za-z0-9])R[0-9]+(?![A-Za-z0-9])", text)
        invalid = set(refs) - candidates.keys()
        if invalid:
            errors[field] = f"核对 {sorted(invalid)} 对应说法。仅保留有效原文支持的判断，正文不写资料编号"
        mentions.extend(k for k in refs if k not in item.evidence_ids)
    if item.finding != "无法判断" or item.evidence_ids:
        if error := citation_error(item.evidence_ids, candidates):
            errors["evidence_ids"] = "准备判断 " + error
    return errors, list(dict.fromkeys(mentions))


def checked_assessment(reply: dict, payload: dict, *, gaps: list | None = None, partial: bool = False) -> tuple:
    """首次集中报告可修字段。partial 表示纠错已结束，只保留核实项。gaps 接收缺口。"""
    ids = {a["id"] for a in payload["recent_training"]["key"]}
    items = reply.get("readiness")
    findings, issues, missing = [], {}, []
    labels = {}
    for index, raw in enumerate(items if isinstance(items, list) else ()):
        try:
            item = _Finding.model_validate(raw)
        except ValidationError:
            missing.append(f"第{index+1}条准备判断格式不完整，未采用。")
            continue
        if item.event_m is not None and item.event_m not in payload.get("task", {}).get("events_m", []):
            missing.append(f"第{index+1}条判断不属于本次比赛，未采用。")
            continue
        # 缺少真实活动时不能让纠错模型换一个编号，把原判断套到另一堂课。
        if not set(item.activity_ids) <= ids:
            missing.append(f"第{index+1}条判断的活动不在本次记录中，未采用。")
            continue
        item.activity_ids = list(dict.fromkeys(item.activity_ids))
        item.evidence_ids = list(dict.fromkeys(item.evidence_ids))
        errors, mentions = _check_finding(item, payload)
        if errors:
            issues.update({("readiness", index, key): hint for key, hint in errors.items()})
            missing.append(f"第{index+1}条准备判断的赛历或资料未核实，未采用。")
            continue
        row = item.model_dump(exclude_unset=True)
        if mentions:
            row["mentioned_ids"] = mentions
        # 只能从单堂且有依据的判断推断负荷。不能把“无法判断”理解为低强度。
        if item.finding == "无法判断" or len(item.activity_ids) != 1:
            row.pop("training_purpose", None)
            row.pop("high_intensity", None)
        elif item.training_purpose or item.high_intensity is not None:
            labels.setdefault(item.activity_ids[0], []).append(row)
        if row not in findings:
            findings.append(row)

    if issues and not partial:
        raise InvalidOutline("；".join(issues.values()), fields=issues)
    for key, rows in labels.items():
        # 不让同一堂课的后一条推断覆盖前一条。仅撤销相互冲突的属性。
        for field in ("training_purpose", "high_intensity"):
            if len({r[field] for r in rows if r.get(field) is not None}) > 1:
                missing.append(f"{key} 的训练目的或强度判断冲突，冲突项保持未知。")
                for row in rows:
                    row.pop(field, None)
    focus = payload.get("todo", {}).get("method_activity")
    if focus and not any(r["area"] == "训练方法" and r["activity_ids"] == [focus] for r in findings):
        missing.append(f"{focus} 未单独核实训练方法，仅参考已知记录。")
    if not findings:
        missing.append("没有可核实的准备判断，能力和恢复程度未知，仅参考已有训练事实。")
    if gaps is not None:
        gaps.extend(dict.fromkeys(missing))
    return findings, checked_requests(reply, payload)
