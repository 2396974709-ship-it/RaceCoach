"""把每日排课的简短回复转换为内部课表。只补确定信息，冲突不覆盖原值。"""

import re
from copy import deepcopy
from math import ceil, isfinite

from racecoach.domain.intake import EXERCISES
from racecoach.domain.running_volume import recovery_time
from racecoach.domain.plan_outline import InvalidOutline, citation_error


def allowed_support(goal):
    """补充依据可来自同目的资料或本次检索的通用恢复资料，仍需核对项目。"""
    return set(goal["source_ids"]).union(goal.get("support_ids", []))


def citation_options(goal, event, scopes):
    """工作段校验、自动清理及纠错共用同一份主依据和补充依据清单。"""
    if event not in goal["events_m"]:
        return [], []
    main = [k for k in goal["source_ids"] if event in scopes.get(k, [])]
    return main, sorted(k for k in allowed_support(goal) if event in scopes.get(k, []))


def _named_refs(value):
    """按完整编号识别显式引用，避免把 D10 当作 D1。"""
    return set(re.findall(r"(?<![A-Za-z0-9])D[0-9]+(?![0-9])", str(value)))


def block_sources(block):
    """返回主来源及补充来源，兼容只有 source_id 的草稿。格式错误的字段留给结构校验。"""
    extra = block.get("support_ids")
    ids = [block.get("source_id"), *(extra if isinstance(extra, list) else [])]
    return [k for k in ids if isinstance(k, str)]


def prefix_sources(block, prefix):
    """合并各周时给全部来源加周编号，避免不同周的 D1 指向同一条资料。"""
    block["source_id"] = prefix + block["source_id"]
    if "support_ids" in block:
        block["support_ids"] = [prefix + k for k in block["support_ids"]]


def _alias(item, old, key, path):
    """同义字段只保留一份，冲突时拒绝任选其一。"""
    if old not in item:
        return
    value = item.pop(old)
    if key in item and (item[key] != value or isinstance(value, bool) != isinstance(item[key], bool)):
        raise InvalidOutline(f"{path} 的 {old} 与 {key} 不一致")
    item[key] = value


def _exercise(block, path):
    """仅合并同单位的组次与秒数。目录只用于补齐缺失的默认单位。"""
    entry = EXERCISES.get(block["type"], {}).get(str(block.get("exercise")))
    if entry:
        block.setdefault("unit", entry[0])
    if block.get("unit") == "reps":
        _alias(block, "reps_per_set", "amount", path)
    # 动作仅做一组时没有组间间隔。动作间恢复另用 after_block，不能一并删除。
    if block.get("sets") == 1:
        for key in ("rest_between_s", "rest_s", "between_sets"):
            block.pop(key, None)
    _alias(block, "rest_between_s", "rest_s", path)
    if type(block.get("between_sets")) is int:
        _alias(block, "between_sets", "rest_s", path)
    # 跑步示例是动作字段的重复副本时才可省略，保留其他内容供校验。
    example = block.get("example")
    if example is None or (isinstance(example, dict) and block.get("unit") == "reps"
            and {k: v for k, v in example.items() if v is not None} ==
            {"sets": block.get("sets"), "reps_per_set": block.get("amount")}):
        block.pop("example", None)


def without_final_transition(blocks):
    """末段没有下一段，after_block 执行零次。保留组间、趟间恢复和独立放松，不改原稿。"""
    if isinstance(blocks, list) and blocks and isinstance(blocks[-1], dict) and "after_block" in blocks[-1]:
        last = blocks[-1].copy()
        del last["after_block"]
        return [*blocks[:-1], last]
    return blocks


def _empty_transition(value):
    """判断重复组合中末段是否只写了占位，避免覆盖真实的轮间恢复。"""
    marker = {"mode": "continuous"}
    return value is None or value == marker or value == [marker] or value == {"steps": [marker]}


def expand_sequence(blocks):
    """展开交替练习供原有统计与纠错共用。组间恢复只发生在相邻轮之间。"""
    result = []
    for item in blocks:
        if not isinstance(item, dict) or "sequence" not in item:
            result.append(item)
            continue
        parts, repeat = item["sequence"], item.get("repeat")
        # 限制展开后的内存用量，防止错误计数放大模型输出。
        if (set(item) - {"sequence", "repeat", "between_rounds"} or type(repeat) != int or repeat < 2
                or not isinstance(parts, list) or not parts or not all(isinstance(p, dict) for p in parts)
                or len(result) + len(parts) * repeat > 512 or not _empty_transition(parts[-1].get("after_block"))
                or not isinstance(item.get("between_rounds"), dict)):
            raise InvalidOutline("重复组合须给出练习顺序、轮数和轮间衔接，末段不重复写恢复，展开最多512段")
        for index in range(repeat):
            result.extend(deepcopy(parts))
            result[-1].pop("after_block", None)
            if index + 1 < repeat:
                result[-1]["after_block"] = deepcopy(item["between_rounds"])
    return result


def _repair_effort_unit(block, goal):
    """仅在同一目标明确写出完全相同的自评百分比时纠正单位，绝不根据数字猜测强度。"""
    target = block.get("target")
    if not isinstance(target, dict) or target.get("unit") != "rpe" or block.get("subpurpose"):
        return False
    low, high = target.get("min"), target.get("max")
    if not (type(low) in (float, int) and type(high) in (float, int) and 10 < low <= high <= 100):
        return False
    basis = str(target.get("basis", ""))
    intensity = str(goal.get("intensity", ""))
    if not re.search(r"自评|主观用力", basis) or re.search(
            r"心率|有氧速度|最大速度|最高速度|实测速度|摄氧量|1RM|RPE|阈值配速|比赛配速|每公里|秒|非自评|不采用", basis + intensity, re.I):
        return False
    # 限定到该周目的唯一自评区间，排除多套强度、部分重合、区间倒置及单位歧义。
    text = re.sub(r"\s+", "", intensity).replace("％", "%")
    matches = list(re.finditer(r"(?:自评|主观用力)(?:用力|强度)?(?:约为|约|为|[:：])?"
                         r"(\d+(?:\.\d+)?)(?:%?[-–—~～至到](\d+(?:\.\d+)?))?%", text))
    if len(matches) != 1:
        return False
    if re.search(r"(?:不按|不使用|不用|避免|禁止|并非|不能|不要|不建议|非)(?:采用)?(?:自评|主观用力)", text):
        return False
    # 区间首端可省略百分号，去掉已确认的表达后不应再有其他百分比。
    if text.count("%") != matches[0].group().count("%"):
        return False
    first, last = matches[0].groups()
    if (float(first), float(last or first)) != (low, high):
        return False
    target["unit"] = "percent"
    return True


def _sync_support(row, goals, scopes):
    """同步原稿已引用的适用编号，只删除未依赖的越界补充项，不改处方和依据文字。"""
    removed = set()
    for block in row["blocks"]:
        if not isinstance(block, dict):
            continue
        extra = block.get("support_ids")
        if extra is None:
            extra = []
        goal = goals.get(str(block.get("goal_id")))
        event = block.get("event_m", row.get("event_m"))
        primary = block.get("source_id")
        evidence = block.get("evidence")
        if (not goal or not isinstance(extra, list) or not all(isinstance(k, str) for k in extra)
                or primary not in goal["source_ids"] or event not in goal["events_m"]
                or event not in scopes.get(primary, []) or not isinstance(evidence, dict)
                or not evidence.get("summary") or not evidence.get("application")):
            continue
        _, allowed = citation_options(goal, event, scopes)
        # 更换主依据后，原主依据仍可能被用来比较剂量。仅保留已登记且适用的显式引用。
        registered = row.get("evidence_ids")
        if isinstance(registered, list):
            named = _named_refs(evidence)
            keep = [k for k in allowed if k in registered and k in named and k != primary and k not in extra]
            if keep:
                extra = block["support_ids"] = extra + keep
        # 不推断原文上限、范围或恢复条款来自哪份资料。文字点名的错引须连同说明一起纠正。
        if evidence.get("kind") != "principle":
            continue
        used = _named_refs({k: v for k, v in block.items() if k != "support_ids"})
        used.update(_named_refs(row.get("reason")))
        redundant = {k for k in extra if k in scopes and k not in allowed and k not in used}
        if redundant:
            block["support_ids"] = [k for k in extra if k not in redundant]
            removed.update(redundant)
    if removed and isinstance(row.get("evidence_ids"), list):
        # 同一编号仍可能支持另一项目的工作段、热身或放松。
        for block in row["blocks"]:
            if isinstance(block, dict):
                removed.difference_update(block_sources(block))
        for key in ("warmup_ids", "cooldown_ids"):
            if isinstance(row.get(key), list):
                removed.difference_update(k for k in row[key] if isinstance(k, str))
        row["evidence_ids"] = [k for k in row["evidence_ids"] if not isinstance(k, str) or k not in removed]


def normalize_daily(reply, payload):
    """不改模型原稿。按本周唯一目的绑定项目和动作类型，引用列表从工作段生成。"""
    result = deepcopy(reply)
    # 仅显式 false 是无风险占位，真值和异常类型不在这里消除。
    if result.get("needs_safety_review") is False:
        result.pop("needs_safety_review")
    if result.get("status") != "draft" or not isinstance(result.get("sessions"), list):
        return result
    result.setdefault("gaps", [])
    goals = {g["id"]: g for g in payload["week_goal"]["purposes"]}
    scopes = {s["id"]: s.get("allowed_events_m", []) for s in payload.get("sources", [])}
    errors = {}
    for pos, row in enumerate(result["sessions"]):
        if not isinstance(row, dict) or not isinstance(row.get("blocks"), list):
            continue
        try:
            _normalize_session(row, goals, result)
            _sync_support(row, goals, scopes)
        except InvalidOutline as error:
            # 原稿仍在调用方。收齐有冲突的课次，让同一轮重排只替换这些日期。
            errors["sessions", pos] = str(error)
    if errors:
        raise InvalidOutline("；".join(dict.fromkeys(errors.values())), fields=errors)
    return result


def _normalize_session(row, goals, result):
    """整理单课副本，按周目标补齐唯一值，转换说明汇入本批 gaps。"""
    row["blocks"] = without_final_transition(expand_sequence(row["blocks"]))
    refs, purposes = [], []
    for index, block in enumerate(row["blocks"]):
        if not isinstance(block, dict):
            continue
        path = f"{row.get('date')} 第{index+1}项"
        for field in ("between_reps", "between_sets", "after_block"):
            if isinstance(block.get(field), list):
                block[field] = {"steps": block[field]}
        # 只在名称唯一且未指定编号时补齐，绝不覆盖冲突值。
        if not block.get("goal_id"):
            title = block.get("purpose") or (row.get("purpose") if len(row["blocks"]) == 1 else None)
            matches = [g["id"] for g in goals.values() if g["purpose"] == title]
            if len(matches) == 1:
                block["goal_id"] = matches[0]
        goal = goals.get(str(block.get("goal_id")))
        if goal:
            kind = "running" if goal["kind"] == "run" else goal["kind"]
            block.setdefault("type", kind)
            if len(goal["events_m"]) == 1:
                block.setdefault("event_m", goal["events_m"][0])
            if _repair_effort_unit(block, goal) and isinstance(result.get("gaps"), list):
                result["gaps"].append(f"{path} 与本周训练目标 {goal['id']} 的自评百分比一致，已将误填的 RPE 单位改为百分比，数值未变。")
            if goal["purpose"] not in purposes:
                purposes.append(goal["purpose"])
        evidence = block.get("evidence")
        if isinstance(evidence, dict):
            # 示例结构归工作段。两处都写时仅合并相同内容。
            if block.get("type") == "running" and "example" in evidence:
                example = evidence.pop("example")
                if "example" in block and block["example"] != example:
                    raise InvalidOutline(f"{path} 的课例结构不一致")
                block["example"] = example
            for key in ("per_session", "max_work_m", "inclusive"):
                if key in block:
                    if key in evidence and block[key] != evidence[key]:
                        raise InvalidOutline(f"{path} 的原文限制冲突")
                    evidence[key] = block.pop(key)
        if block.get("type") == "running":
            # 单组单趟不发生组间或趟间衔接。多组或多趟仍须保留连续执行的含义。
            if block.get("sets") == block.get("reps_per_set") == 1:
                for key in ("between_sets", "between_reps"):
                    block.pop(key, None)
            # 3组各1趟与1组3趟都只有一种间隔。仅在唯一恢复对象错位时移至对应字段。
            if type(block.get("sets")) is int and type(block.get("reps_per_set")) is int:
                for count, other, correct, misplaced in (
                    ("sets", "reps_per_set", "between_sets", "between_reps"),
                    ("reps_per_set", "sets", "between_reps", "between_sets"),
                ):
                    if (block[count] > 1 and block[other] == 1 and block.get(correct) is None
                            and isinstance(block.get(misplaced), dict)):
                        block[correct] = block.pop(misplaced)
            # 每组只有一趟时组内间隔次数为零。另一个有效恢复已明确时，
            # 只移除零次执行的字段，保留提示供复核，不改变任何实际休息时长。
            for count, key, active in (("reps_per_set", "between_reps", "between_sets"),
                                       ("sets", "between_sets", "between_reps")):
                if (block.get(count) == 1 and block.get(active) and block.get(key)
                        and (block.get("sets") != 1 or block.get("reps_per_set") != 1)
                        and isinstance(result.get("gaps"), list)):
                    block.pop(key)
                    result["gaps"].append(f"{path} 的 {key} 执行次数为零，复核时请确认组次。")
            for key in ("between_reps", "between_sets", "after_block"):
                rest = block.get(key)
                if isinstance(rest, dict):
                    _alias(rest, "type", "mode", path)
                    _alias(rest, "amount_s", "duration_s", path)
        elif isinstance(block.get("type"), str) and block["type"] in EXERCISES:
            _exercise(block, path)
        refs.extend(block_sources(block))
    for field in ("warmup_ids", "cooldown_ids"):
        if isinstance(row.get(field), list):
            refs.extend(k for k in row[field] if isinstance(k, str))
    if refs:
        existing = row.get("evidence_ids")
        if existing is None or isinstance(existing, list) and all(isinstance(k, str) for k in existing):
            row["evidence_ids"] = list(dict.fromkeys([*(existing or []), *refs]))
    projects = {b["event_m"] for b in row["blocks"] if isinstance(b, dict) and type(b.get("event_m")) is int}
    if len(projects) == 1:
        row.setdefault("event_m", next(iter(projects)))
    if purposes:
        # 组合课第一段可能只是辅助练习，主目的可以放在后面。
        main = next((goals[str(b["goal_id"])]["purpose"] for b in row["blocks"]
                     if isinstance(b, dict) and not b.get("subpurpose")
                     and str(b.get("goal_id")) in goals), purposes[0])
        row.setdefault("purpose", main)


def timed_seconds(item):
    """仅所有工作段、恢复和热身放松均有明确秒数时，复算整课时长。"""
    if item.warmup_s is None or item.cooldown_s is None:
        return None
    if any(not (getattr(b, "duration_s", None) or getattr(b, "unit", None) == "duration")
           for b in item.blocks):
        return None
    # 距离、心率或条件控制恢复时，不能用已知小计覆盖模型给出的整课预约时长。
    for block in item.blocks:
        for key in ("between_reps", "between_sets", "after_block"):
            rest = getattr(block, key, None)
            if rest and not recovery_time(rest.model_dump(exclude_none=True), 1)[1]:
                return None
    # 比例恢复可产生小数秒，整课预约精确到秒，避免把每次恢复分别取整。
    total = item.warmup_s + item.cooldown_s + sum(b.minimum_seconds() for b in item.blocks)
    if not isfinite(total) or total > 86400:
        raise InvalidOutline("计时课总时长无效")
    return ceil(total)


def check_links(reply, payload):
    """一次列齐所有错引和强度基准错误，避免修完第一处才发现第二处。"""
    if reply.get("status") != "draft" or not isinstance(reply.get("sessions"), list):
        return
    goals = {g["id"]: g for g in payload["week_goal"]["purposes"]}
    scopes = {s["id"]: s["allowed_events_m"] for s in payload["sources"]}
    errors = {}
    for i, row in enumerate(reply["sessions"]):
        if not isinstance(row, dict) or not isinstance(row.get("blocks"), list):
            continue
        # 先核对每段课例。换课例时整课引用由程序同步重建，不让模型再改一次。
        valid_refs, session_sources = set(), {}
        rebuilding = False
        for j, b in enumerate(row["blocks"]):
            if not isinstance(b, dict):
                continue
            g = goals.get(str(b.get("goal_id")))
            if not g:
                continue
            path = ("sessions", i, "blocks", j)
            event = b.get("event_m", row.get("event_m"))
            refs, support = citation_options(g, event, scopes)
            # 主引、补充引用各自核对，不能因为主引出错就遗漏补充引用。
            primary_bad = b.get("source_id") not in refs
            extra = b.get("support_ids", [])
            extra_bad = extra is not None and (not isinstance(extra, list) or any(k not in support for k in extra))
            if primary_bad:
                errors[path + ("source_id",)] = f"主依据仅可选 {refs}，无依据请报缺口"
            if extra_bad:
                errors[path + ("support_ids",)] = f"补充资料仅可选 {support}，没有则用空列表"
            if primary_bad or extra_bad:
                rebuilding = True
            if primary_bad or extra_bad or _named_refs(b.get("evidence", {})).difference(support):
                errors[path + ("evidence",)] = (
                    f"按 {event} 米核对。主依据仅限 {refs}，补充限 {support}。"
                    "只解释最终实际采用的依据，不提移除的编号。无正面依据返回 knowledge_gap。")
            valid_refs.update(block_sources(b))
            session_sources.update({key: scope for key, scope in scopes.items() if event in scope})
            target = b.get("target")
            if isinstance(target, dict) and target.get("unit") == "percent":
                if any(k in str(target.get("basis")) for k in ("秒", "每公里", "最高速度", "实测速度", "比赛配速")):
                    errors[path + ("target", "basis")] = "仅在原值确属主观用力时返回字符串「个人自评用力，100%为全力」，否则报告缺口"
        refs = row.get("evidence_ids")
        if not rebuilding and valid_refs and isinstance(refs, list) and all(isinstance(k, str) for k in refs):
            error = citation_error(refs, session_sources)
            missing = valid_refs.difference(refs)
            if error or missing:
                errors["sessions", i, "evidence_ids"] = (error or "") + f" 整课应包含练习来源 {sorted(valid_refs)}"
    if errors:
        raise InvalidOutline("引用或百分比基准需核对", fields=errors)
