"""把单课负荷和已确认的训练明细整理成可引用的事实。只发送白名单内的指标。"""

import json
import re
from dataclasses import dataclass

from racecoach.domain.intake import CATALOG, preferred_laps
from racecoach.domain.knowledge import MAX_QUERIES
from racecoach.domain.training_load import AMOUNTS, summarize_load

SPORTS = {"run": "跑步", "strength": "力量", "conditioning": "体能", "technique": "技术",
          "cycling": "骑行", "swimming": "游泳", "other": "其他"}
_PURPOSES = {value: label for label, value in CATALOG["sprint_purposes"].items() if value}
_ACTIONS = {row[0]: row[1] for group in CATALOG["exercises"].values() for row in group}
_UNITS = {"reps": "次", "distance_m": "米", "duration_ms": "秒"}
_GOALS = {code: label for label, code in CATALOG["strength_goals"].items() if code}
_MAX_DETAILS = 40
MISSING_LAST_BOUT = "缺少单独确认的最后一趟，无法按分圈或整组平均值评价末趟"


def _strength_goal(raw: dict, row) -> str | None:
    """手动课和归课直接读，单条高驰课从当前补录读。调用前已核对版本。"""
    data = json.loads(row["supplement_json"] or "{}") if row["source"] == "coros" else raw
    return _GOALS.get(data.get("strength_goal"))


def _search_terms(session: dict, goal: str | None, question: str, queries: list[str]) -> list[str]:
    """用原始记录中的动作、目的补查，保留首个主题和用户明确问到的动作。"""
    actions = [_ACTIONS.get(item.get("exercise_key") or item.get("drill_key"))
               for items in session["exercises"].values() for item in items]
    purposes = [_PURPOSES.get(group["purpose"]) for group in session["sprint_groups"]]
    actions = [name for name in actions if name]
    actions.sort(key=lambda name: name not in question)
    goals = [name.split("（")[0] for name in (goal, *purposes) if name and name != "其他"]
    goals.sort(key=lambda name: name not in question)
    topics = [*actions[:1], *goals, *actions[1:]]
    category = SPORTS.get(session["kind"], "其他") + "训练"
    words = [*queries[:1], *topics, category, *queries[1:]]
    return list(dict.fromkeys(words))[:MAX_QUERIES]


@dataclass(frozen=True)
class _Fact:
    """展示文字与同一来源的数值一起传递。单位放在字段名中，缺失值不按零处理。"""

    text: str
    values: dict | None = None
    missing: str | None = None


def _work_values(work: dict) -> dict:
    """只保留运动量字段，不把原始工作段编号发给模型。"""
    return {key: work[key] for key in ("distance_m", "duration_ms", "recovery_ms") if work.get(key) is not None}


def _set_details(session: dict) -> list[_Fact]:
    """按实际录入行保留每组完成量和负重。克换公斤，毫秒换秒，百分比按原值显示。"""
    lines = []
    for items in session["exercises"].values():
        for item in items:
            name = _ACTIONS.get(item.get("exercise_key") or item.get("drill_key"), "未指定动作")
            parts = [name, f"{item['set_count']} 组" if item.get("set_count") else "组数未知"]
            for unit, field in AMOUNTS.items():
                if item.get(field) is not None:
                    value = item[field] / (1000 if unit == "duration_ms" else 1)
                    parts.append(f"每组 {value:g} {_UNITS[unit]}")
            if item.get("added_weight_g") is not None:
                parts.append(f"负重 {item['added_weight_g'] / 1000:g} 公斤")
            if item.get("percent_1rm") is not None:
                parts.append(f"最大重量的 {item['percent_1rm']:g}%")
            values = {k: item[k] for k in ("set_count", *AMOUNTS.values(), "added_weight_g", "percent_1rm")
                      if item.get(k) is not None}
            missing = not item.get("set_count") or not any(k in values for k in AMOUNTS.values())
            lines.append(_Fact("原记录，" + "，".join(parts), values, "组数或每组用量未知" if missing else None))
    return lines


def _focus(details: list[_Fact], question: str) -> list[_Fact]:
    """保留用户指定的圈、组、趟、动作和末段，在预算内按原顺序返回。"""
    count = len(details)
    if count <= _MAX_DETAILS:
        return details
    targets = [f"第 {int(n)} {unit}" for n, unit in re.findall(r"第\s*(\d{1,6})\s*([圈组趟])", question)]
    targets.extend(name for name in _ACTIONS.values() if name in question)
    priority = [i for i, line in enumerate(details) if any(t in line.text for t in targets)]
    # 用户点名整组时，仍应先保留该组结尾，再按顺序补其余明细。
    last_matches = [max((i for i in priority if t in details[i].text), default=count - 1) for t in targets]
    # 最后一趟后面还可能有力量练习或放松圈，按类别分别保留末项。
    tail = [max((i for i, line in enumerate(details) if unit in line.text), default=count - 1)
            for unit in ("趟", "圈", "组")]
    order = dict.fromkeys([count - 1, *tail, *last_matches, *priority, *range(count)])
    selected = sorted(list(order)[:_MAX_DETAILS])
    return [details[i] for i in selected] + [
        _Fact(f"共 {count} 条明细，仅列出 {_MAX_DETAILS} 条，未列出的内容无法评价", missing="明细已截取")]


def _bout(work: dict) -> str:
    """只在同一趟的距离、用时齐全时计算配速。未知恢复不能当零秒。"""
    meters, ms, rest = (work.get(k) for k in ("distance_m", "duration_ms", "recovery_ms"))
    parts = []
    if meters is not None:
        parts.append(f"{meters} 米")
    if ms is not None:
        parts.append(f"{ms / 1000:g} 秒")
    if meters and ms:
        minutes, seconds = divmod(round(ms / meters, 2), 60)
        parts.append(f"配速 {int(minutes)} 分 {seconds:g} 秒/公里")
    if rest is not None:
        parts.append(f"随后恢复 {rest / 1000:g} 秒")
    return "，".join(parts) or "未记录距离和时间"


def _details(session: dict, raw: dict, exercises: list[dict]) -> list[_Fact]:
    """补录优先。没有确认过的逐趟记录时只描述来源分圈，避免把每圈都算成一趟。"""
    lines = []
    groups = session["sprint_groups"]
    for index, group in enumerate(groups, 1):
        # 归课按每个工作段保存一项，不能据此断言运动员分了几个大组。
        combined = session["source"] == "combined"
        parts = [f"第 {index} 趟" if combined else f"第 {index} 组共 {group['reps']} 趟"]
        if group["purpose"] in _PURPOSES:
            parts.append(_PURPOSES[group["purpose"]])
        intensity = group["intensity"]
        if intensity is not None:
            parts.append("自评全力" if intensity == "all_out" else f"自评 {intensity}%")
        if not group["bouts"]:
            for key, label, divisor, unit in (("distance_m", "每趟", 1, "米"), ("duration_ms", "每趟", 1000, "秒")):
                total = group[key]["value"]
                if total is not None:
                    parts.append(f"{label} {total / group['reps'] / divisor:g} {unit}")
            if group["reps"] > 1 and group["recovery_ms_per_rep"] is not None:
                parts.append(f"趟间恢复 {group['recovery_ms_per_rep'] / 1000:g} 秒")
        values = {"reps": group["reps"], "intensity": intensity}
        if combined and len(group["bouts"]) == 1:
            parts.append(_bout(group["bouts"][0]))
            values.update(_work_values(group["bouts"][0]))
            lines.append(_Fact("，".join(parts), values))
            continue
        if not group["bouts"]:
            for key in ("distance_m", "duration_ms"):
                total = group[key]["value"]
                if total is not None:
                    values[key + "_per_rep"] = total / group["reps"]
            values["recovery_ms_per_rep"] = group["recovery_ms_per_rep"]
        lines.append(_Fact("，".join(parts), values, "强度未记录" if intensity is None else None))
        for number, work in enumerate(group["bouts"], 1):
            lines.append(_Fact(f"第 {index} 组第 {number} 趟，{_bout(work)}", _work_values(work)))
    for item in exercises:
        parts = [_ACTIONS.get(item["exercise"], "未指定动作")]
        sets, amount, unit = item["sets"], item["amount"], item["unit"]
        divisor = 1000 if unit == "duration_ms" else 1
        if sets["known"] == sets["total"]:
            parts.append(f"{sets['value']} 组")
        if item["per_set"] is not None:
            parts.append(f"每组 {item['per_set'] / divisor:g} {_UNITS[unit]}")
        if amount["known"] == amount["total"]:
            parts.append(f"共 {amount['value'] / divisor:g} {_UNITS[unit]}")
        if len(parts) == 1:
            parts.append("组数或每组用量未记全")
        values = {}
        if sets["known"] == sets["total"]:
            values["set_count"] = sets["value"]
        if unit and amount["known"] == amount["total"]:
            values[unit] = amount["value"]
            if item["per_set"] is not None:
                values[AMOUNTS[unit]] = item["per_set"]
        lines.append(_Fact("动作合计，" + "，".join(parts), values,
                           None if unit in values else "组数或每组用量未记全"))
    if not groups and session["source"] == "coros" and session["kind"] == "run":
        laps = preferred_laps(raw, session["observed_distance_m"])
        for number, lap in enumerate(laps, 1):
            phase = {"work": "跑动", "recovery": "恢复", "warmup": "热身", "cooldown": "放松"}.get(lap.get("phase"))
            lines.append(_Fact(f"高驰第 {number} 圈（{phase or '用途未知'}），{_bout(lap)}",
                               _work_values(lap), None if phase else "分圈用途未知"))
    return lines


def needs_heart_rate(question: str) -> bool:
    """只有明确问心率时才把心率发给模型。本机查看不受此限制。"""
    return bool(re.search(r"心率|心跳|bpm|\bhr\b", question, re.I))


def session_facts(row, question: str | None = None) -> dict[str, str]:
    """本机直接查看时可包含心率。按问题选取明细时复用和模型相同的顺序。"""
    return session_context(row, question, [])[0]


def session_context(row, question: str | None, queries: list[str]) -> tuple[dict[str, str], list[str]]:
    """保留本机查看接口，只返回可读事实和搜索词。"""
    facts, terms, _, _ = session_material(row, question, queries)
    return facts, terms


def session_material(row, question: str | None, queries: list[str]) -> tuple[dict, list, list, dict]:
    """同一份负荷报告同时生成事实和搜索词，不依赖页面文案反查动作。"""
    goal = None
    report = summarize_load([row])
    session = report["sessions"][0]
    raw = json.loads(row["data_json"])
    lines = [_Fact(SPORTS.get(session["kind"], "其他训练"))]
    formal, estimate = session["formal_running_m"], session["estimated_running_m"]
    if formal and formal["value"] is not None:
        label = "正式跑量" if formal["complete"] else "仅已确认部分"
        lines.append(_Fact(f"{label} {formal['value']} 米", {"distance_m": formal["value"]},
                           None if formal["complete"] else "仅部分跑量已确认"))
    if estimate and estimate["basis"] == "coros":
        lines.append(_Fact(f"高驰总距离 {estimate['value']} 米，仅供估算，可能包含热身或放松",
                           {"estimated_m": estimate["value"]}, "正式距离未确认"))
    if session["observed_duration_ms"]:
        name = "全课时长" if session["session_duration_ms"] else "记录时长（可能不含恢复）"
        minutes, seconds = divmod(session["observed_duration_ms"] / 1000, 60)
        lines.append(_Fact(f"{name} {int(minutes)} 分 {seconds:g} 秒",
                           {"duration_ms": session["observed_duration_ms"]},
                           None if session["session_duration_ms"] else "可能不含恢复"))
    if session["rpe"] is not None:
        lines.append(_Fact(f"全课用力评分 {session['rpe']}/10", {"rpe_out_of_10": session["rpe"]}))
    if session["srpe"] is not None:
        lines.append(_Fact(f"主观负荷 {session['srpe']:.2f}", {"srpe_au": session["srpe"]}))
    else:
        lines.append(_Fact("未同时确认全课时长与用力评分，主观负荷未知", missing="时长或评分未确认"))
    load = session["coros_load"]
    if load["value"] is not None:
        lines.append(_Fact(f"高驰负荷 {load['value']}（有评分的记录 {load['known']}/{load['total']}）",
                           {"coros_load": load["value"]}, None if load["known"] == load["total"] else "部分记录未评分"))
    for key, name in (("average_heart_rate_bpm", "平均心率"), ("max_heart_rate_bpm", "最高心率")):
        if raw.get(key) is not None and (question is None or needs_heart_rate(question)):
            lines.append(_Fact(f"{name} {raw[key]} 次/分", {key: raw[key]}))
    if session["needs_review"]:
        lines.append(_Fact("来源记录有变化，需重新确认明细，暂不判断训练效果", missing="来源版本变化"))
    else:
        goal = _strength_goal(raw, row)
        if goal:
            lines.append(_Fact("力量目的为" + goal))
        details = _details(session, raw, report["exercises"])
        # 汇总与原组次分开。只有一行且没有重量时，汇总已包含该行的全部信息。
        sets = _set_details(session)
        has_weight = any(item.get("added_weight_g") is not None or item.get("percent_1rm") is not None
                         for item in session["exercises"]["strength"])
        if len(sets) > len(report["exercises"]) or has_weight:
            details.extend(sets)
        if question and re.search(r"最后(?:一|1)?趟|末趟", question):
            groups = session["sprint_groups"]
            if not groups or not groups[-1]["bouts"]:
                lines.append(_Fact(MISSING_LAST_BOUT, missing="末趟未确认"))
        lines.extend(_focus(details, question or ""))
    facts = {f"F{n}": item.text for n, item in enumerate(lines, 1)}
    metadata = {key: {"values": item.values or {}, "version": row["version"],
                      "supplement_version": row["supplement_version"],
                      "complete": item.missing is None, "missing_reason": item.missing}
                for key, item in zip(facts, lines)}
    terms = _search_terms(session, goal, question or "", queries) if queries else []
    # 用已经过版本校验的记录决定示例，不依靠用户在问题中提及的其他项目。
    topics = []
    if session["kind"] == "run" or session["sprint_groups"]:
        topics.append("running")
    if session["kind"] == "strength" or session["exercises"]["strength"] or goal:
        topics.append("strength")
    if any(session["kind"] == k or session["exercises"][k] for k in ("technique", "conditioning")):
        topics.append("drills")
    return facts, terms, topics, metadata
