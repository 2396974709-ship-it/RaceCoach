"""按分配目标核对每日草稿。模型只安排练习，目标归属、数量与整周剩余额度由程序复算。"""

from math import isfinite
import re

from racecoach.domain.daily_fields import block_sources, allowed_support
from racecoach.domain.plan_outline import InvalidOutline
from racecoach.domain.planned_load import running_metrics
from racecoach.domain.running_volume import recovery_steps, recovery_time, distance_sum, planned_volume
from racecoach.domain.weekly_load import source_checks


def week_budget(week: dict, segment: dict, sessions: list[dict]) -> dict:
    """跨阶段沿用同一周总量。前段有未知距离时只报已知小计，不捏造精确余量。"""
    previous = [s for s in sessions if s["week"] == week["week"] and s["kind"] == "training"]
    runs = [running_metrics(b, s["purpose"]) for s in previous for b in s["blocks"] if b["type"] == "running"]
    total = planned_volume(previous, runs)["total"]
    later = [part for part in week["segments"] if part["start"] > segment["end"]]
    future = [t for part in later for t in part["targets"]]
    # 新分配已估算后段完整距离。旧草稿没有拆分时，仅预留可复算的工作跑。
    reserve = sum(part["planned_m"][0] if "planned_m" in part else
                  sum(t["minimum"] for t in part["targets"] if t["kind"] == "run" and t["unit"] == "m")
                  for part in later)
    goal = week.get("total_goal_m")
    low, high = total["known_range"] or [0, 0]
    complete = total["known"] == total["total"]
    # 给模型本段真正可用的区间，前段估算有波动时按最保守端点预留。
    feasible = None
    if goal and complete and "planned_m" in segment and all("planned_m" in part for part in later):
        lower = max(segment["planned_m"][0], goal["minimum"] - low - sum(s["planned_m"][1] for s in later))
        upper = min(segment["planned_m"][1], goal["maximum"] - high - reserve)
        if lower <= upper:
            feasible = [lower, upper]
    return dict(previous_total=total, later_minimum_m=reserve, segment_range_m=feasible,
                later_targets=[{k: t[k] for k in ("purpose", "dates", "unit", "effort", "kind")} for t in future],
                available_max_m=goal["maximum"] - low - reserve if goal else None,
                remaining_min_m=max(0, goal["minimum"] - high) if goal and complete else None)


def _amount(block: dict, run: dict | None, unit: str):
    """返回本练习的工作量或范围。恢复不算正式练习，计时跑仅按配速或已核对的历史记录估距。"""
    if unit in ("sessions", "qualitative"):
        return None
    if run is not None:
        if unit == "m":
            return run["distance_m"]["value"] or run.get("estimated_m")
        seconds = run["duration_ms"]["value"]
        if seconds:
            return seconds / 60000
        if "estimated_ms" in run:
            return [v / 60000 for v in run["estimated_ms"]]
        return None
    if unit == "sets":
        return block["sets"]
    if {"min": "duration", "m": "distance", "reps": "reps"}[unit] != block["unit"]:
        raise InvalidOutline(f"{block['goal_id']} 的动作单位无法核对 {unit} 目标")
    return block["sets"] * block["amount"] / (60 if unit == "min" else 1)


def _compare(label: str, actual: dict, goal: dict, flags: list) -> str:
    """区间完全偏离时退回；部分相交或不完整时明确标记待复核。"""
    low, high = actual["known_range"] or [0, 0]
    if not isfinite(high):
        raise InvalidOutline(f"{label} 合计超出范围")
    complete = actual["known"] == actual["total"]
    if low > goal["maximum"] + 1e-6 or (complete and high + 1e-6 < goal["minimum"]):
        raise InvalidOutline(f"{label} 已知范围 {low:g}–{high:g}，目标 {goal['minimum']:g}–{goal['maximum']:g}，请调整练习")
    if not complete:
        flags.append(label + "缺少可换算数据")
        return "unknown"
    if low + 1e-6 < goal["minimum"] or high > goal["maximum"] + 1e-6:
        flags.append(label + "只有部分范围符合目标")
        return "partial"
    return "within"


def _intensity(block: dict, goal: dict) -> None:
    """速度练习只记录自评百分比。最大用力不能标成轻松，恢复慢跑不得快于同段工作配速。"""
    target = block["target"]
    # 新排课只对显式短跑标记沿用用户的百分比约定。旧分配接口保留专项速度约定。
    if (block.get("sprint_purpose") or goal["purpose"] == "专项速度" and not goal.get("estimated")) and target["unit"] != "percent":
        raise InvalidOutline.at("短跑目的已明确时使用自评百分比", "target")
    if target["unit"] == "percent":
        if re.search(r"秒|每公里|最高速度|实测速度|比赛配速", target["basis"]):
            raise InvalidOutline.at("百分比表示主观用力，不是计时或实测速度比例", "target", "basis")
        target["basis"] = "个人自评用力，100% 为全力"
    if ((target["unit"] == "rpe" and target["max"] == 10)
            or (target["unit"] == "percent" and target["max"] == 100)) and not block.get("hard", goal["effort"] == "hard"):
        raise InvalidOutline.at("全力刺激与本次分配的强度冲突，请核实目的和强度", "target")
    for name in ("between_reps", "between_sets", "after_block"):
        for rest in recovery_steps(block.get(name)):
            if rest.get("distance_m") and rest.get("duration_s") and rest.get("mode") == "jog":
                if rest["duration_s"] * 1000 / rest["distance_m"] < 60:
                    raise InvalidOutline.at("慢跑恢复的米数和秒数不匹配，请核对单位", name)


def _shared_examples(row, flags):
    """每份组合原例只存一次。按引用顺序对应原例各段，不能跨资料拼接同一课例。"""
    examples = row.get("examples") or {}
    groups = {}
    for i, block in enumerate(row["blocks"]):
        key = block.get("example_ref")
        if key:
            if key not in examples:
                raise InvalidOutline.at("请引用本课已有的课例编号", "blocks", i, "example_ref")
            groups.setdefault(key, []).append(i)
    resolved = {}
    for key, parts in examples.items():
        indices = groups.get(key, [])
        if not indices:
            raise InvalidOutline.at("整课课例未被引用，请核对课例编号", "examples", key)
        if len({row["blocks"][i].get("source_id") for i in indices}) != 1:
            raise InvalidOutline.at("同一原例应来自同一主资料", "examples", key)
        # 个人安排可以拆分或合并工作段。段数不同时保留整份原例，避免把第一个原段错配给每段。
        if isinstance(parts, str):
            flags.append(f"{row['date']} 课例 {key} 按原文说明复核，未推测原例数量")
        elif len(indices) == len(parts):
            resolved.update(zip(indices, parts))
        else:
            flags.append(f"{row['date']} 课例 {key} 原有{len(parts)}段，实际安排{len(indices)}段，需整体复核调整依据")
    return resolved


def _compare_example(block: dict, flags: list, shared=None, *, reviewed=False) -> None:
    """分别复算原例与建议。允许个体化调整，差异交给独立复核核实。"""
    example = shared or block.get("example")
    if not example:
        if block["evidence"]["kind"] == "example" and not block.get("example_ref"):
            if not reviewed:
                # 旧分段接口没有整课集中复核，保留其原始校验约定。
                raise InvalidOutline.at("缺少原例结构", "example")
            # 有明确来源但缺结构化原例时，使用已有原文说明进行独立复核，不要求再造数字。
            flags.append(f"{block['goal_id']} 未提供可复算原例，须按主引用逐项复核原例与个人调整")
        return

    def total(item: dict) -> dict:
        """原例与建议使用同一算式，计时练习不推测跑距。"""
        count = item["sets"] * item["reps_per_set"]
        unit = "distance_m" if "distance_m" in item else "duration_s"
        return {"reps": count, unit: count * item[unit]}

    block["comparison"] = dict(original=total(example), planned=total(block))
    if any(block.get(key) != value for key, value in example.items()):
        flags.append(f"{block['goal_id']} 调整了课例，需对照个人记录复核组数、趟数和每趟安排")


def _check_session(row: dict, goals: dict, amounts: dict, runs: list, flags: list, sources: dict) -> None:
    """每块只计入一个目标。混合课可以有多个目的，按当天实际练习核对项目及强度。"""
    day = row["date"]
    hard = False
    main = False
    by_goal = {}
    errors = {}
    examples = _shared_examples(row, flags)
    # 无配速的距离跑、计次力量等无法推算工作用时，保留缺口，不把整课剩余时间算作训练量。
    seconds = row.get("warmup_s", 0) + row.get("cooldown_s", 0)
    duration_known = "warmup_s" in row and "cooldown_s" in row
    for bi, block in enumerate(row["blocks"]):
        goal = goals.get(block.get("goal_id"))
        kind = "run" if block["type"] == "running" else block["type"]
        if not goal or day not in goal["dates"] or kind != goal["kind"] or block["event_m"] != goal["event_m"]:
            raise InvalidOutline(f"{day} 练习的 goal_id、项目、类别或日期与分配不符")
        if block.get("purpose", goal["purpose"]) != goal["purpose"]:
            errors["blocks", bi, "purpose"] = f"{day} {goal['goal_id']} 应为{goal['purpose']}"
        block["purpose"] = goal["purpose"]
        main |= not block.get("subpurpose") and row["purpose"] == goal["purpose"] and row["event_m"] == goal["event_m"]
        # 当前段标注优先。没有分段强度的旧课表才退回整课值，避免末段覆盖前段。
        hard |= block.get("hard", goal["effort"] == "hard")
        if block.get("subpurpose"):
            flags.append(f"{day} 新增辅助目的 {block['subpurpose']}，须复核组合依据")
        if block.get("weight_kg"):
            flags.append(f"{day} 核对负重 {block['weight_kg']} 公斤与个人能力，依据不足改相对负重")
        refs = block_sources(block)
        if block.get("source_id") not in goal["source_ids"] or not set(refs) <= allowed_support(goal).intersection(row["evidence_ids"]):
            raise InvalidOutline(f"{day} {goal['goal_id']} 须在本课引用对应资料 {goal['source_ids']}")
        if not all(k in sources for k in refs) or not block.get("evidence"):
            raise InvalidOutline("每项练习需提供来源、资料含义和个人安排依据")
        run = None
        if kind == "run":
            try:
                _compare_example(block, flags, examples.get(bi), reviewed=goal.get("estimated", False))
            except InvalidOutline as exc:
                if not exc.fields:
                    raise
                errors.update(exc.under("blocks", bi).fields)
            # 课例和强度互不依赖。保留原始序号，同一堂课的其他工作段仍要校验。
            try:
                _intensity(block, goal)
            except InvalidOutline as exc:
                if not exc.fields:
                    raise
                errors.update(exc.under("blocks", bi).fields)
            run = running_metrics(block, goal["purpose"])
            # 页面展示和周汇总使用同一份工作段合计，不把估算回填到每趟距离。
            if "estimated_m" in run and block.get("pace_source"):
                block["estimated_m"] = run["estimated_m"]
            runs.append(run)
            duration = _amount(block, run, "min")
            duration_known &= duration is not None
            seconds += (duration[1] if isinstance(duration, list) else duration or 0) * 60
            duration_known &= run["recovery_ms"]["known"] == run["recovery_ms"]["total"]
            seconds += (run["recovery_ms"]["value"] or 0) / 1000
            if block["target"]["unit"] in ("s_per_km", "s_per_rep"):
                flags.append(f"{day} {goal['goal_id']} 需复核配速依据")
        else:
            duration_known &= block["unit"] == "duration"
            if block["unit"] == "duration":
                seconds += block["amount"] * block["sets"]
            seconds += block.get("rest_s", 0) * (block["sets"] - 1)
            for name, n in (("between_sets", block["sets"] - 1), ("after_block", 1)):
                work = block["amount"] if block["unit"] == "duration" else 0
                rest, known = recovery_time(block.get(name), work * (block["sets"] if name == "after_block" else 1))
                seconds += rest * n
                duration_known &= known
        # 组合课辅助内容计入整课及自身目的，不占主目的的单课额度。
        group_key = (goal["goal_id"], block.get("subpurpose"))
        by_goal.setdefault(group_key, []).append((block, run))
        # 新周目标是预估值。按次的力量动作不能从次数反推分钟，真实动作量另行统计。
        # 明确的单课上限仍在下方按原单位严格核对。
        expected_unit = {"min": "duration", "m": "distance", "reps": "reps"}.get(goal["unit"])
        if (goal.get("estimated") and run is None and expected_unit and expected_unit != block["unit"]):
            amount = None
        else:
            amount = _amount(block, run, goal["unit"])
        if not block.get("subpurpose"):
            amounts[goal["goal_id"]].setdefault(day, []).append(amount)
    if not main:
        errors["purpose",] = f"{day} 主目的须与本课至少一个目标相同"
    if row.get("high_intensity") != hard:
        errors["high_intensity",] = f"{day} high_intensity 应与本课是否有重点刺激一致，若冲突请报告缺项"
    if errors:
        raise InvalidOutline("；".join(dict.fromkeys(errors.values())), fields=errors)
    # 同一目的拆成多个动作或工作段时，先合计再检查，避免把单课范围误当成每组要求。
    for (key, secondary), items in by_goal.items():
        blocks = [block for block, _ in items]
        goal = goals[key]
        running = goal["kind"] == "run"
        if secondary:
            goal = {k: v for k, v in goal.items() if k != "evidence"}
        for item in ([goal] if "evidence" in goal else []) + blocks:
            constraint = item["evidence"].get("per_session")
            if not constraint:
                continue
            unit = constraint["unit"]
            if running and unit not in ("m", "min"):
                raise InvalidOutline("跑步单课范围须使用米或分钟")
            values = [_amount(block, run, unit) for block, run in items]
            state = _compare(f"{day} {key} 单课{unit}", distance_sum(values), constraint, flags)
            if goal.get("estimated") and state != "within":
                raise InvalidOutline(f"{day} {key} 无法核实原文单课范围")
        if not running:
            continue
        # 周分配和每日新查的资料都可能给出限制，两边都要检查。
        cited = [dict(goal, evidence=b["evidence"], evidence_ids=block_sources(b)) for b in blocks]
        limits, _ = source_checks(([goal] if "evidence" in goal else []) + cited)
        measured = distance_sum([_amount(block, run, "m") for block, run in items])
        for limit in limits:
            bound = limit["meters"]
            low, high = measured["known_range"] or (0, 0)
            if low > bound or (low == bound and not limit["inclusive"]):
                raise InvalidOutline(f"{day} {key} 违反原文单课距离上限 {bound:g} 米")
            if not measured["range_m"] or high > bound or (high == bound and not limit["inclusive"]):
                if goal.get("estimated"):
                    raise InvalidOutline(f"{day} {key} 无法确认全部距离符合原文上限")
                flags.append(f"{day} {key} 无法确认全部距离符合原文上限")
    if not duration_known:
        flags.append(f"{day} 缺少可复算的练习、热身或放松时长")
    elif abs(seconds - row["duration_s"]) > 1:
        flags.append(f"{day} 分段合计最长约 {seconds:g} 秒，需核对整课 {row['duration_s']} 秒")


def _distance_gaps(rows: list[dict], goals: dict, weekly: bool) -> None:
    """在整周累计之前找出所有缺项，按原字段纠错。纯时间目标不强制提供公里数。"""
    fields = {}
    for i, row in enumerate(rows):
        prefix = ("sessions", i)
        for bi, block in enumerate(row["blocks"]):
            if block["type"] != "running":
                continue
            goal = goals[block["goal_id"]]
            path = prefix + ("blocks", bi)
            if ((weekly or goal["unit"] == "m") and block.get("duration_s")
                    and block["target"]["unit"] != "s_per_km" and not block.get("estimated_speed_mps")):
                if block["target"]["unit"] not in ("bpm", "rpe") or goal["effort"] == "hard":
                    raise InvalidOutline(f"{row['date']} {goal['purpose']}无法核实距离，保留强度，按有依据的米数排课或报告缺项")
                fields[path + ("distance_basis",)] = (
                    "计时跑缺估距依据，选本批同强度可比连续跑 activity_ids 并填 reason。"
                    "目标心率或RPE区间须覆盖参照记录的对应均值，缺依据时返回 gaps")
            if not weekly:
                continue
            for key in ("warmup_run_m", "cooldown_run_m"):
                if row.get(key) is None:
                    fields[prefix + (key,)] = "填本课实际计划跑动米数，无跑动填0，未知报告缺项"
            for key in ("between_reps", "between_sets", "after_block"):
                rest = block.get(key) or {}
                if rest.get("mode") == "jog" and not rest.get("distance_m"):
                    fields[path + (key, "distance_m")] = "填单次恢复慢跑的计划米数，须与秒数和依据一致"
    if fields:
        raise InvalidOutline("距离无法核实，请仅补充标出的跑量依据", fields=fields)


def check_targets(rows: list[dict], target: dict, sources: dict) -> dict:
    """核对本段每个目的的日期、单位、数量，再以整周口径检查累计距离。"""
    goals = {t["goal_id"]: t for t in target["targets"]}
    amounts = {key: {} for key in goals}
    flags, runs, checks = [], [], []
    daily = {}
    for index, row in enumerate(rows):
        start = len(runs)
        try:
            _check_session(row, goals, amounts, runs, flags, sources)
        except InvalidOutline as exc:
            raise exc.under("sessions", index) from exc
        # 同日两练共享一天的统计。沿用周报的计算方式，避免重复累加恢复跑。
        sessions, work = daily.setdefault(row["date"], ([], []))
        sessions.append(row)
        work.extend(runs[start:])
        if any(b.get("estimated_speed_mps") for b in row["blocks"]):
            flags.append(f"{row['date']} 计时跑按历史均速估算，需复核活动类型、强度与可比性")
    _distance_gaps(rows, goals, target["whole_week_m"] is not None)
    for key, goal in goals.items():
        days = amounts[key]
        label = f"{key} {goal['purpose']}({goal['unit']})"
        if set(days) != set(goal["dates"]):
            raise InvalidOutline(f"{label} 缺少日期 {sorted(set(goal['dates']) - set(days))}")
        unit = goal["unit"]
        # 各日分别达标，不能用某天少跑抵消另一天超量。同日两练则合计后再比较。
        if count := goal.get("dose_days"):
            if unit != "m" or count != len(days):
                raise InvalidOutline(f"{label} 单日工作量与训练日数不一致")
            daily_goal = {k: goal[k] / count for k in ("minimum", "maximum")}
            for day, parts in days.items():
                _compare(f"{day} {label} 单日工作量", distance_sum(parts), daily_goal, flags)
        values = [v for group in days.values() for v in group]
        # sessions 按目的涉及的日期去重，与分配阶段使用相同口径。
        actual = distance_sum([len(days)] if unit == "sessions" else values)
        if unit == "qualitative":
            status = "qualitative"
            flags.append(label + "仅确认已安排，剂量待复核")
        else:
            status = _compare(label, actual, goal, flags)
        # 每日累计按实际工作量扣减。缺失数据时不把余量推测为零。
        balance = []
        previous_values = []
        for day in sorted(days):
            previous_values.extend([1] if unit == "sessions" else days[day])
            used = distance_sum(previous_values)["range_m"]
            remaining = None
            if used and unit != "qualitative":
                remaining = [max(0, goal["minimum"] - used[1]), goal["maximum"] - used[0]]
            balance.append(dict(date=day, remaining=remaining))
        checks.append(dict(balance=balance, goal_id=key, purpose=goal["purpose"], unit=unit, dates=sorted(days),
                           actual=actual["known_range"], expected=[goal.get("minimum"), goal.get("maximum")],
                           status=status))
    volume = planned_volume(rows, runs)["total"]
    budget = target["budget"]
    previous = budget["previous_total"]
    cumulative = distance_sum([v["known_range"] or [0, 0] for v in (previous, volume)])
    for key in ("known", "total"):
        cumulative[key] = previous[key] + volume[key]
    status = "unquantified"
    if goal := target["whole_week_m"]:
        if any(t["kind"] == "run" for t in budget["later_targets"]):
            status = "pending"
            if cumulative["known_range"][0] + budget["later_minimum_m"] > goal["maximum"] + 1e-6:
                raise InvalidOutline("本段跑量挤占后段必需工作距离，请按 available_max_m 调整")
        else:
            status = _compare("整周总跑量(米)，含热身、放松及恢复跑", cumulative, goal, flags)
    return dict(week=target["week"], start=target["start"], end=target["end"], purposes=checks,
                daily_volume={day: planned_volume(items, work) for day, (items, work) in daily.items()},
                total_status=status, cumulative_known_m=cumulative["known_range"], review=flags)
