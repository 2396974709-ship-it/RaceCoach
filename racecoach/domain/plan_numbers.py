"""周计划的确定性计算。只换算明确单位、日期与边界，不替运动员选择训练剂量。"""

from copy import deepcopy
from math import isfinite
import re
from unicodedata import normalize

from racecoach.domain.running_volume import weekly_balance


def explicit_limit(quote):
    """只读取唯一且带距离单位的明确上限，不猜测课例或多种条件的适用性。"""
    text = normalize("NFKC", quote).lower()
    matches = re.findall(r"(?:总距离|总工作距离|工作总距离)\s*(<=|≤|<)\s*(\d+(?:\.\d+)?)\s*(公里|千米|km|米|m)(?![a-z/])", text)
    # “控制在 2 公里以内”可能与课例同时出现。只认明确的距离单位和单一边界。
    matches.extend(("≤", value, unit) for value, unit in re.findall(
        r"控制在\s*(\d+(?:\.\d+)?)\s*(公里|千米|km|米|m)\s*以内", text))
    if len(matches) != 1:
        return None
    sign, value, unit = matches[0]
    meters = float(value) * (1 if unit in ("米", "m") else 1000)
    return (meters, sign != "<") if isfinite(meters) and meters > 0 else None


def normalize_allocation(reply, payload):
    """将明确声明的单日量转换为合计。旧草稿仍读原合计；不接受两套相互冲突的单位。"""
    if reply.get("status") != "draft" or not isinstance(reply.get("weeks"), list):
        return reply
    draft = deepcopy(reply)
    passages = {k: text for s in payload.get("sources", []) for k, text in s.get("passages", {}).items()}
    for week in draft["weeks"]:
        if not isinstance(week, dict) or not isinstance(week.get("targets"), list):
            continue
        for target in week["targets"]:
            if not isinstance(target, dict):
                continue
            days = target.get("dates")
            if not isinstance(days, list) or not days or not all(isinstance(d, str) for d in days):
                continue
            count = len(set(days))
            # 只有目标上的重复次数可以移除。真正的课表数组、冲突次数和安全反馈必须保留。
            if type(target.get("sessions")) is int and target["sessions"] == count:
                del target["sessions"]
            if target.get("kind") != "run" or target.get("unit") != "m":
                continue
            if "minimum" not in target and "maximum" not in target:
                fields = ("per_day_min_m", "per_day_max_m")
                if all(type(target.get(k)) in (int, float) and 0 < target[k] < 1e308 / count for k in fields):
                    target["minimum"], target["maximum"] = (target.pop(k) * count for k in fields)
                    # 后续移动日期时不能因改变次数而悄悄改变单次剂量。
                    target["dose_days"] = count
            evidence = target.get("evidence")
            quote = target.get("quote")
            if not isinstance(evidence, dict) or not isinstance(quote, str):
                continue
            # 只核对模型明确采用的同一总距离上限，不把资料中的其他数字强加给个人。
            excerpt = passages.get(quote, "")
            limit = explicit_limit(excerpt)
            # 模型归纳和原文都明确指向同一上限时，不能因同时出现课例而丢失上限。
            summary = evidence.get("summary")
            if limit and isinstance(summary, str) and evidence.get("max_work_m") is None:
                stated = explicit_limit(summary)
                # 摘要允许近似表述，精确数值和是否含边界始终以引用原文为准。
                if not stated:
                    stated = explicit_limit(re.sub(
                        r"(?:总量|总距离|总工作距离|工作总量|总里程)约?\s*(\d+(?:\.\d+)?\s*(?:公里|千米|km|米|m))以?内",
                        r"控制在\1以内", summary))
                if stated == limit:
                    evidence["max_work_m"] = limit[0]
            if limit and evidence.get("max_work_m") == limit[0]:
                evidence["inclusive"] = limit[1]
                per = evidence.get("per_session")
                if isinstance(per, dict) and type(per.get("minimum")) in (int, float) and per == dict(unit="m", minimum=0, maximum=limit[0]):
                    evidence.pop("per_session")
                    evidence["kind"] = "limit"
    return draft


def week_changes(weeks, median_m):
    """按最终周目标复算相邻周及历史对比，比赛另列。未知周或零基数不计算增长率。"""
    previous = None
    for week in weeks:
        if "purposes" in week and not week.get("work_only"):
            week["balance"] = weekly_balance(week)
        goal = week.get("total_goal_m")
        if not goal:
            previous = None
            continue
        lo, hi = goal["minimum"], goal["maximum"]
        mid = (lo + hi) / 2
        change = dict(midpoint_m=mid, history_median_m=median_m,
                      vs_median_pct=round(100 * (mid / median_m - 1), 2) if median_m else None)
        if previous and previous["week"] + 1 == week["week"]:
            prior = previous["total_goal_m"]
            base = (prior["minimum"] + prior["maximum"]) / 2
            change.update(previous_week=previous["week"], previous_m=prior,
                          midpoint_delta_m=mid-base, vs_previous_pct=round(100*(mid/base-1), 2) if base else None,
                          minimum_increase_m=max(0, lo-prior["maximum"]),
                          hard_day_delta=week["hard_days"]-previous["hard_days"])
        week["changes"] = change
        previous = week
