"""复核协议和草稿修改边界。模型提出问题和修改建议，程序掌握覆盖范围与写权限。"""

from copy import deepcopy
from datetime import date
from typing import Literal

from pydantic import Field, ValidationError

from racecoach.domain.knowledge import MAX_QUERIES, normalize_search_text
from racecoach.domain.plan_facts import contradiction
from racecoach.domain.plan_outline import InvalidOutline
from racecoach.domain.weekly_load import Text
from racecoach.domain.weekly_overview import Strict, Volume
from racecoach.domain.running_volume import weekly_balance


class Issue(Strict):
    """问题定位到本批实际对象，专业修改须有可追溯的原文。"""

    level: Literal["warning", "error"]
    scope: Literal["phase", "week", "session", "block"]
    target_ids: list[Text] = Field(min_length=1)
    fact: Text
    reason: Text
    evidence_ids: list[Text]


class Evaluation(Strict):
    """已检查编号要完整覆盖本批，不能用一句通过代替逐项核对。"""

    status: Literal["pass", "revise"]
    checked_ids: list[Text]
    issues: list[Issue]


class EvidenceRequest(Strict):
    """修改模型一次列出缺依据的问题和检索词，项目范围由后端从问题对象取得。"""

    status: Literal["need_evidence"]
    issue_ids: list[Text] = Field(min_length=1)
    reason: Text
    terms: list[Text] = Field(min_length=1, max_length=MAX_QUERIES)


class Change(Strict):
    """一个对象只能改一次，可同时解决多个已授权问题。"""

    target_id: Text
    issue_ids: list[Text] = Field(min_length=1)
    fields: dict = Field(min_length=1)
    reason: Text
    evidence_ids: list[Text] = Field(min_length=1)


class Revision(Strict):
    """需要扩大范围时保留原稿，不接受半份修改。"""

    status: Literal["revised"]
    changes: list[Change] = Field(min_length=1)


def _validate(schema, reply):
    """只输出结构错误位置，避免把整段课表写入错误提示。"""
    try:
        return schema.model_validate(reply)
    except ValidationError as exc:
        raise InvalidOutline(f"复核返回格式错误 {exc.errors()[0]['loc']}") from None


def _refs(ids, targets, scopes, payload):
    """逐个对象检查项目适用范围，禁止跨项目借用专属资料。"""
    allowed = {s["id"]: set(s["allowed_events_m"]) for s in payload["sources"]}
    if not ids:
        return
    # 兼项问题可以分别引用两篇原文。每个对象都要有依据，每条引用也必须至少适用一个对象。
    groups = [set(scopes[t]["events_m"]) for t in targets]
    if (not set(ids) <= allowed.keys()
            or any(not any(allowed[k] & group for k in ids) for group in groups)
            or any(not any(allowed[k] & group for group in groups) for k in ids)):
        raise InvalidOutline("复核引用超出本批资料或目标项目范围")


def checked_review(reply, payload):
    """校验全覆盖、问题对象和证据。提醒不触发修订。"""
    # 依据不足交给上层拆批或记录缺口，不当作格式错误重试。
    if isinstance(reply, dict) and reply.get("status") == "insufficient":
        reason = reply.get("reason")
        return dict(status="insufficient", reason=reason[:500] if isinstance(reason, str) and reason.strip()
                    else "缺少必要的复核资料")
    result = _validate(Evaluation, reply)
    checks = payload["checks"]
    if sorted(result.checked_ids) != sorted(checks["required_ids"]):
        raise InvalidOutline("checked_ids 应完整、不重复地列出本批 required_ids")
    scopes = checks["targets"]
    for item in result.issues:
        for text in (item.fact, item.reason):
            if error := contradiction(text, payload.get("task", {}).get("entries", [])):
                raise InvalidOutline(error)
        # 周复核提供了逐日信息，模型偶尔将 W 编号误标为课次。仅校正已授权的周编号。
        if item.scope == "session" and all(scopes.get(k, {}).get("scope") == "week" for k in item.target_ids):
            item.scope = "week"
        if any(scopes.get(k, {}).get("scope") != item.scope for k in item.target_ids):
            raise InvalidOutline("问题涉及未授权对象或错误层级")
        if item.level == "error" and not item.evidence_ids:
            raise InvalidOutline("必须修改的问题缺少原文依据")
        _refs(item.evidence_ids, item.target_ids, scopes, payload)
    if (result.status == "revise") != any(i.level == "error" for i in result.issues):
        raise InvalidOutline("复核结论与问题等级不一致")
    return result.model_dump()


def checked_changes(reply, payload):
    """核对补丁是否完整回应问题，并限制每个问题可触及的对象。"""
    issues = {i["id"]: i for i in payload["issues"]}
    if reply.get("status") == "need_evidence":
        request = _validate(EvidenceRequest, reply)
        if not set(request.issue_ids) <= issues.keys():
            raise InvalidOutline("补查只能针对本批问题")
        terms = list(dict.fromkeys(" ".join(normalize_search_text(t).split()) for t in request.terms))
        if any(not t or len(t) > 60 or "\x00" in t for t in terms):
            raise InvalidOutline("补查请使用 1 至 60 字的训练术语")
        return dict(request.model_dump(), terms=terms)
    if reply.get("status") == "unresolved":
        reason = reply.get("reason")
        return dict(status="unresolved", reason=reason[:500] if isinstance(reason, str) else "缺少可行修改方案")
    result = _validate(Revision, reply)
    seen, resolved = set(), set()
    for change in result.changes:
        key = change.target_id
        if key in seen or key not in payload["editable_ids"]:
            raise InvalidOutline("重复或越权修改")
        for issue in change.issue_ids:
            if issue not in issues or key not in issues[issue]["editable_ids"]:
                raise InvalidOutline("修改不属于指定问题")
        _refs(change.evidence_ids, [key], payload["draft"]["targets"], payload)
        # 主动声明原资料不足的修改，不能补查后又只引用原来的诊断依据。
        supplement = payload["draft"].get("supplement")
        if supplement and set(change.issue_ids).intersection(supplement["issue_ids"]):
            if not set(change.evidence_ids).intersection(supplement["source_ids"]):
                raise InvalidOutline("缺依据的问题须引用适用的补查原文，否则返回 unresolved")
        seen.add(key)
        resolved.update(change.issue_ids)
    if resolved != issues.keys():
        raise InvalidOutline("本批仍有未回应的必要问题")
    return result.model_dump()


def weekly_issues(week, check):
    """按周归集可验证的矛盾。未量化、部分重叠只提示，已知下限超标仍须修订。"""
    issues = []

    def add(fact, reason, level="error"):
        """事实来自复算，不捏造引用。修改时再提供本周获准的依据。"""
        issues.append(dict(level=level, scope="week", target_ids=[f"W{week['week']}"],
                           fact=fact, reason=reason, evidence_ids=[]))

    balance = None if week.get("work_only") else weekly_balance(week)
    target = week.get("total_goal_m")
    if target:
        expected = [target["minimum"], target["maximum"]]
        if balance and balance["status"] in ("below", "above"):
            add(f"工作段与辅助跑合计 {balance['accounted_m']} 米，周目标 {expected} 米",
                "已分配的跑量和周目标区间不相交")
        status = check["total_status"]
        if status in ("below", "above", "unknown", "partial", "near"):
            wording = {"near": "在预估区间外但偏差不超过5%", "below": "低于下限", "above": "高于上限", "unknown": "估距不完整", "partial": "区间部分重叠"}
            add(f"课表已知跑量 {check['total']['known_range']} 米，周目标 {expected} 米",
                wording[status], "error" if status in ("below", "above") else "warning")
        if not week.get("volume_basis"):
            add("周跑量未单列原文原则与个人推导", "请结合本周引用、历史和阶段核实预估", "warning")
    goals = {g["id"]: g for g in week["purposes"]}
    for item in check["purposes"]:
        key = item["goal_id"]
        goal = goals[key]
        if item["status"] == "missing" and goal.get("role") == "main":
            add(f"缺少主要目的 {key} {goal['purpose']}", "周规划要求的主要目的未安排任何工作段")
        elif item["status"] in ("above", "below"):
            amount = item["expected"]
            add(f"{key} {goal['purpose']} 已知量 {item['known_range']}，预计 "
                f"{[amount['minimum'], amount['maximum']]} {amount['unit']}", "目的工作量与预计区间不相交")
    return issues


def objects(plan, weekly, schedule):
    """生成稳定地址。工作段按课号和顺序定位，比赛和禁练日只读。"""
    result = {}

    def register(key, scope, row, events, week=None):
        """不允许阶段编号与周或课编号互相覆盖。"""
        if key in result:
            raise InvalidOutline("计划对象编号重复")
        result[key] = (dict(scope=scope, events_m=events, week=week), row)

    for p in plan["phases"]:
        register(p["id"], "phase", p, p["events_m"])
    weeks = {w["week"]: w for w in weekly["weeks"]}
    for n, w in weeks.items():
        register(f"W{n}", "week", w, w["events_m"], n)
    for s in schedule["sessions"]:
        events = {b["event_m"] for b in s.get("blocks", [])}
        n = s["week"]
        register(s["id"], "session", s, sorted(events) or weeks[n]["events_m"], n)
        for j, b in enumerate(s.get("blocks", []), 1):
            register(f"{s['id']}.B{j}", "block", b, [b["event_m"]], n)
    return result


def signals(schedule):
    """按日去重找连续训练、连续重点刺激与未落实目的。事实不自动升级为专业结论。"""
    days = {}
    for s in schedule["sessions"]:
        if s["kind"] in ("training", "race"):
            days[s["date"]] = days.get(s["date"], False) or s.get("high_intensity") or s["kind"] == "race"

    def streaks(dates):
        """跨周、阶段连续计算，返回首末日与天数。"""
        runs = []
        for day in sorted(dates):
            if runs and (date.fromisoformat(day) - date.fromisoformat(runs[-1][1])).days == 1:
                runs[-1][1] = day
                runs[-1][2] += 1
            else:
                runs.append([day, day, 1])
        return [r for r in runs if r[2] > 1]

    checks = schedule["checks"]
    return dict(active_runs=streaks(days), hard_runs=streaks(d for d in days if days[d]),
                unknown_weeks=[c["week"] for c in checks if c["total_status"] == "unknown"],
                missing=[[c["week"], g["goal_id"]] for c in checks for g in c["purposes"] if g["status"] == "missing"])


# 禁止修改身份、赛历、日期和原文上限。结构调整后按原周输入重新校验。重新排阶段边界需要上游重新规划。
EDITABLE = {
    "phase": {"objective", "load_strategy", "transition_criteria"},
    "week": {"objective", "training_days", "hard_days", "total_goal_m", "basis", "purpose_m"},
    "session": {"blocks", "purpose", "evidence_ids", "examples", "warmup_ids", "cooldown_ids", "start", "duration_s", "venue", "reason", "high_intensity", "warmup", "cooldown",
                "warmup_run_m", "cooldown_run_m", "warmup_s", "cooldown_s"},
    "block": {"hard", "subpurpose", "sets", "reps_per_set", "distance_m", "duration_s", "target", "between_reps", "between_sets", "after_block",
              "amount", "rest_s", "weight_kg", "percent_1rm", "intensity"},
}


def apply_changes(plan, weekly, schedule, changes):
    """在隔离副本合并整轮。任何非法字段、无效修改或互相覆盖都撤销整轮。"""
    if schedule.get("status") != "draft" or plan.get("status") != "draft" or weekly.get("status") != "draft":
        raise InvalidOutline("只允许修改未启用草稿")
    candidate = deepcopy((plan, weekly, schedule))
    index = objects(*candidate)
    touched = set()
    for change in changes:
        key, fields = change["target_id"], change["fields"]
        if key in touched or key not in index:
            raise InvalidOutline("同一轮不能重复修改同一对象")
        meta, row = index[key]
        scope = meta["scope"]
        before = deepcopy(row)
        if scope == "week":
            if row.get("work_only") and "purpose_m" in fields:
                raise InvalidOutline("各目的跑量由实际课表复算，不能另填")
            if fields.keys() & {"training_days", "hard_days", "total_goal_m", "purpose_m"} and (
                    not fields.get("basis") or fields["basis"] == row.get("basis")):
                raise InvalidOutline("调整周目标须说明新的个人依据")
            if "total_goal_m" in fields and fields["total_goal_m"] is None:
                raise InvalidOutline("不得删除原有跑量目标")
        if scope == "session" and row["kind"] not in ("training", "rest"):
            raise InvalidOutline("比赛、待晋级和不可用日期不可修改")
        if scope == "session" and fields.get("kind") == "rest" and row["kind"] == "training":
            if set(fields) != {"kind", "reason"} or any(k.startswith(key + ".") for k in touched):
                raise InvalidOutline("改为休息时只提供 kind 和 reason，不能同时修改工作段")
            row.clear()
            row.update({k: before[k] for k in ("date", "week", "phase_id", "id")})
        elif scope == "session" and fields.get("kind") == "training" and row["kind"] == "rest":
            if set(fields) - EDITABLE[scope] - {"kind", "blocks", "purpose", "event_m", "evidence_ids"}:
                raise InvalidOutline("新增训练不能改动日期或编号")
        elif not fields.keys() <= EDITABLE[scope] or scope == "block" and (
                index[key.split(".")[0]][1]["kind"] != "training"):
            raise InvalidOutline("字段越权或与同轮修改冲突")
        if scope == "session" and before["kind"] == "rest" and fields.get("kind") != "training" and set(fields) != {"reason"}:
            raise InvalidOutline("休息日不能直接填写工作段参数")
        if scope == "session" and "blocks" in fields:
            if any(k.startswith(key + ".") for k in touched) or not isinstance(fields["blocks"], list):
                raise InvalidOutline("整体替换与工作段修改不能同时提交")
            if not fields["blocks"] or not all(isinstance(b, dict) for b in fields["blocks"]):
                raise InvalidOutline("工作段列表无效")
            # 不允许通过重写工作段绕过原文明示的训练量约束。
            for old in before.get("blocks", []):
                basis = old.get("evidence") or {}
                if not any(k in basis for k in ("per_session", "max_work_m")):
                    continue
                if not any(b.get("goal_id") == old.get("goal_id") and b.get("evidence") == basis
                           and b.get("source_id") == old.get("source_id")
                           and b.get("subpurpose") == old.get("subpurpose") for b in fields["blocks"]):
                    raise InvalidOutline("重排须保留原文明确限制")
        if scope == "block":
            if "subpurpose" in fields and (row.get("evidence") or {}).get("max_work_m") is not None:
                raise InvalidOutline("不能通过改变辅助目的绕过原文上限")
            parent = key.split(".")[0]
            if any(c["target_id"] == parent and "blocks" in c["fields"] for c in changes):
                raise InvalidOutline("不能同时修改整课结构和旧工作段")
            # 单位切换只能给一种新量。旧估距在 recheck 中统一清除。
            if row.get("type") == "running" and len({"distance_m", "duration_s"} & fields.keys()) == 1:
                row.pop("duration_s" if "distance_m" in fields else "distance_m", None)
        if scope == "week" and "purpose_m" in fields:
            # 只允许按原编号调整已有米数区间，不改训练目的、单位或适用项目。
            updates = fields["purpose_m"]
            runs = {g["id"]: g for g in row["purposes"] if g["kind"] == "run"
                    and (g.get("amount") or {}).get("unit") == "m"}
            if not isinstance(updates, dict) or not updates or not updates.keys() <= runs.keys():
                raise InvalidOutline("只能修改本周已按米量化的跑步目的")
            for name, value in updates.items():
                span = _validate(Volume, value)
                if span.minimum > span.maximum:
                    raise InvalidOutline("目的距离上下限颠倒")
                runs[name]["amount"] = dict(unit="m", **span.model_dump())
            fields = {k: v for k, v in fields.items() if k != "purpose_m"}
        # 集中修改和当周纠错都必须保留最初预估，便于独立复核追溯。
        if scope == "week" and row.get("work_only") and "total_goal_m" in fields and row.get("total_goal_m"):
            row.setdefault("original_estimate", deepcopy({k: row.get(k) for k in ("total_goal_m", "basis", "volume_basis")}))
        # 修订后仍保留原引用和原理，个人推导以本轮依据为准，避免沿用旧公里数解释新目标。
        if scope == "week" and row.get("volume_basis") and "basis" in fields:
            row["volume_basis"]["application"] = fields["basis"]
        row.update(fields)
        if row == before:
            raise InvalidOutline("修改没有产生实际变化")
        touched.add(key)
    return candidate
