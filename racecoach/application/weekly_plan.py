"""把阶段、近期负荷和授权原文一次交给模型制定周目标与训练目的。"""

from datetime import date
from itertools import groupby
from statistics import median

from racecoach.domain.daily_fields import block_sources
from racecoach.application.chat_context import ContextLimit, check_plan_request
from racecoach.application.field_evidence import supplement, verify_supplement
from racecoach.application.plan_repair import FieldRepair
from racecoach.application.training_plan import merge_sources, select_sources
from racecoach.application.weekly_load import _running_reference
from racecoach.application.weekly_overview import _windows, _load_sources
from racecoach.domain.plan_facts import checked_notes, race_timing, stage_checks, week_error
from racecoach.domain.plan_numbers import week_changes
from racecoach.domain.plan_outline import InvalidOutline
from racecoach.domain.weekly_plan import validate_weekly_plan


def _context(summary, reference):
    """压缩重复字段，保留训练量来源、记录覆盖率和准备评估的个人依据。"""
    history = summary["history_12w"]["weeks"]
    columns = ("start", "meters", "basis", "training_days", "high", "unknown_intensity", "known", "total", "complete")
    return dict(athlete=summary["athlete"],
                readiness=[{k: v for k, v in a.items() if k not in ("action", "evidence_ids")}
                           for a in summary["readiness"]],
                # 列名只发一次，仍保留每周原值与完整性，空白周不按零跑量处理。
                history_12w=dict(columns=list(columns), rows=[[r[k] for k in columns] for r in history]),
                running_reference={k: v for k, v in reference.items() if k != "weeks"})


def _generate(prompts, request, invoke, hits=None, evidence=None, *, keep_partial=False, retry_missing=False):
    """正式流程返回已核验的周。单批诊断调用保留原先的异常约定。"""
    result = _batch(prompts, request, invoke, hits, evidence, retry_missing=retry_missing)
    if not keep_partial and result["status"] != "draft":
        raise InvalidOutline("；".join(result["gaps"]))
    return result


def _correct_week(prompts, invoke, patch, payload, hits, evidence):
    """只开放校验指出的字段，修完后按相同周窗口和原文重新核验。"""
    reply = patch.draft
    affected = {path[1] for path, _ in patch.locations.values()}
    constraints = [dict(week=w["week"], max_days=w["max_days"], events_m=w["events_m"],
                        race_days=w.get("race_days", []), stages=w["stages"], available_dates=w.get("available_dates", []))
                   for i, w in enumerate(payload["windows"]) if i in affected]
    # 只发送错误所在的目的或周字段，不携带整周的全部目的和无关赛历。
    rows = {}
    activities = [a for r in payload["readiness"] for a in r.get("activity_ids", [])]
    for name, (path, _) in patch.locations.items():
        if path[:1] != ("weeks",) or len(path) < 3:
            raise InvalidOutline("本批结构错误，无法定位到单个字段")
        row = reply["weeks"][path[1]]
        if path[2] == "purposes" and len(path) >= 5:
            row = row["purposes"][path[3]]
        window = payload["windows"][path[1]]
        # 只列与本周、本目的兼容的来源，避免把其他周的编号当成可用示例。
        scope = set(window["events_m"])
        declared = row.get("events_m")
        if isinstance(declared, list):
            scope = scope.intersection(e for e in declared if type(e) is int) or scope
        patch.describe(name, events=window["events_m"], phases=[s["id"] for s in window["stages"]],
                       sources=[s["id"] for s in payload["sources"] if scope.intersection(s["allowed_events_m"])],
                       activities=activities)
        rows[name] = {k: v for k, v in row.items() if k != "purposes" and
                      k in {"week", "id", "purpose", "events_m", "objective", "training_days", path[-1]}}
        rows[name]["week"] = window["week"]
        if path[2] == "volume_basis":
            rows[name].update(volume_basis=row.get("volume_basis"), evidence_ids=row.get("evidence_ids", []))
        if type(path[-1]) is int:
            rows[name][path[-2]] = row.get(path[-2])
    personal = dict(activities=activities, allowed={s["id"]: s["allowed_events_m"] for s in payload["sources"]})
    fields = {k for path, remove in patch.locations.values() if not remove for k in path[2:]}
    if fields & {"total_m", "auxiliary_m", "volume_basis", "total_goal_m", "amount", "training_days", "hard_days", "basis", "days"}:
        personal.update({k: payload[k] for k in ("running_reference", "history_12w", "previous_goals") if k in payload})
    if "intensity" in fields:
        personal.update({k: v for k, v in payload.get("athlete", {}).items() if k in ("references", "fitness")})
    data = dict(repair=patch.issues, affected_rows=rows, constraints=constraints, personal_basis=personal)
    corrected = repair_fields(prompts, invoke, patch, payload, data,
                              "按周规划原字段类型修复编号项。V 是资料，A 是活动。evidence_ids 给出所选 V 编号数组。", hits, evidence)
    return corrected


def repair_fields(prompts, invoke, patch, payload, data, goal, hits=None, evidence=None):
    """周规划和每日排课共用一次字段修正。调用方负责重新验证完整结果。"""
    # 删除多余字段或缩短文字，不需要原文和个人训练资料。
    formatting = all(issue["remove"] or issue["requirement"].startswith("string_too_long:")
                     for issue in patch.issues.values())
    if formatting:
        data = {k: data[k] for k in ("repair", "affected_rows")}
    rows = data["affected_rows"]
    fix = prompts.prepare("fix_fields", todo={"goal": goal},
                          task={"events_m": payload["task"]["events_m"]}, data=data)
    # 沿用原请求已经授权的短编号和原文。按涉及项目优先提供能覆盖完整范围的片段。
    # invoke 会在实际发送前再次核对原文版本和权限。禁止只有编号、没有原文的纠错。
    events = {event for row in rows.values() if isinstance(row.get("events_m"), list)
              for event in row["events_m"] if type(event) is int}
    if not formatting:
        instruction, context = fix
        # 每日纠错优先保留出错练习所引原文，再按本目的补充其他可用依据。
        cited = {k for row in rows.values() for b in row.get("blocks", {}).values() for k in block_sources(b)}
        candidates = {key for g in data["constraints"].get("goals", []) for key in [*g["source_ids"], *g.get("support_ids", [])]} if isinstance(data["constraints"], dict) else set()
        for source in sorted(payload["sources"], key=lambda s: (
                s["id"] not in cited, s["id"] not in candidates, not events.issubset(s["allowed_events_m"]))):
            if candidates and source["id"] not in candidates:
                continue
            context["sources"].append(source)
        check_plan_request(instruction, context)
        if not context["sources"]:
            raise ContextLimit("修正请求无法容纳必要原文")
    answer = invoke(fix, _raw)
    missing = []
    if answer.get("status") == "knowledge_gap" and hits is not None and evidence is not None:
        # 有时模型返回完整路径而非 F 编号。只接受本批登记路径的精确匹配，仍由补查模块校验权限。
        fields = answer.get("fields")
        if isinstance(fields, list) and all(isinstance(f, str) for f in fields):
            # 仅从已授权的路径生成两种拼法。数组下标允许写成 .2 或 [2]，不解析任意表达式。
            aliases = {}
            for name, (path, _) in patch.locations.items():
                aliases[".".join(map(str, path))] = name
                bracketed = "".join(f"[{key}]" if type(key) is int else f".{key}" for key in path)
                aliases[bracketed[1:]] = name
            answer = dict(answer, fields=list(dict.fromkeys(aliases.get(f, f) for f in fields)))
        fix = supplement(prompts, fix, patch, payload, answer, hits, evidence)
        missing = answer["fields"]
        answer = invoke(fix, _raw)
    if answer.get("status") != "corrected" or set(answer) - {"status", "corrections", "basis"}:
        raise InvalidOutline("本批未修正：" + str(answer.get("reason", "无法核对补丁"))[:180])
    values = answer.get("corrections")
    if isinstance(values, dict):
        # 兼容把单个字段名再包一层的返回。只解开完全同名且没有兄弟字段的对象。
        values = dict(values)
        for name, (path, remove) in patch.locations.items():
            value = values.get(name)
            if not remove and isinstance(value, dict) and set(value) == {path[-1]}:
                values[name] = value[path[-1]]
            elif (not remove and payload.get("stage") == "daily_plan" and isinstance(value, dict)
                  and set(value) == {"value"}):
                # 只解开单值包装，仍须通过原字段校验及专业依据检查。
                values[name] = value["value"]
    # 补查结果还须整体核对新增引用，只有普通周目标修正可以按周独立采用。
    corrected = patch.apply({"corrections": values}, independent_weeks=not missing and "windows" in payload)
    if missing:
        verify_supplement(missing, patch, values, answer, corrected, fix[1], payload["stage"] == "daily_plan")
    if payload.get("stage") == "daily_plan":
        # 专业处方的变更必须引用实际发给纠错模型的资料，不能凭周跑量差额补数。
        refs = {s["id"] for s in fix[1]["sources"]}
        for name, (path, remove) in patch.locations.items():
            # 整课预约时间是排程估算，不改动任何工作段剂量，仍检查下限和可用时段。
            if path[2:] == ("duration_s",):
                continue
            if remove or (values[name] is None and path[-1] != "after_block") or path[-1] == "basis" or not set(path).intersection({
                "target", "intensity", "distance_m", "duration_s", "rest_s", "between_sets", "between_reps", "after_block",
                "sets", "reps_per_set", "amount", "weight_kg", "percent_1rm", "warmup_run_m", "cooldown_run_m"
            }):
                continue
            basis = answer.get("basis")
            item = basis.get(name) if isinstance(basis, dict) else None
            ids = item.get("evidence_ids") if isinstance(item, dict) else None
            session = corrected["sessions"][path[1]]
            allowed = session.get("evidence_ids")
            if path[2] == "blocks":
                allowed = block_sources(session["blocks"][path[3]])
                if name in missing:
                    allowed.extend(fix[1]["supplement_ids"])
            if (not isinstance(allowed, list) or not all(isinstance(k, str) for k in allowed)
                    or not isinstance(ids, list) or not ids or not all(isinstance(k, str) and k in refs for k in ids)
                    or not isinstance(item.get("reason"), str) or not item["reason"].strip()
                    or not set(ids) <= set(allowed)):
                raise InvalidOutline(f"{name} 缺少本课适用的修正依据")
    return corrected


def _raw(reply, payload):
    """沿用预览的授权、预算和安全检查，格式校验由本模块统一执行。"""
    return reply


def _check_weeks(draft, payload):
    """逐周独立检查，返回按原始位置索引的通过结果和问题，绝不跳过后续周。"""
    checked, failures = {}, {}
    for i, window in enumerate(payload["windows"]):
        row = draft["weeks"][i]
        if row is None:
            failures[i] = InvalidOutline("请按本周日历补全唯一一份周目标")
            continue
        try:
            checked[i] = validate_weekly_plan(dict(status="draft", weeks=[row]), dict(payload, windows=[window]))
        except InvalidOutline as error:
            failures[i] = error
    return checked, failures


def _unique_weeks(rows):
    """同周仅目标说明和推导文字不同，保留第一份完整原稿。任何处方或引用冲突均留给重排。"""
    candidates = {}
    for row in rows:
        if not isinstance(row, dict) or type(row.get("week")) is not int:
            continue
        number = row["week"]
        first = candidates.setdefault(number, row)
        if first is None or first is row:
            continue
        # 仅忽略顶层两段说明，训练目的内部的强度、方法、恢复等文字必须完全相同。
        keys = (first.keys() | row.keys()) - {"objective", "basis"}
        if any(k not in first or k not in row or first[k] != row[k] for k in keys):
            candidates[number] = None
    return candidates


def _replace_week(request, index, error, checked, invoke):
    """无可修正字段时只请求指定周。前一周已通过时，附上相邻目标用于衔接。"""
    instruction, payload = request
    window = payload["windows"][index]
    local = dict(payload, windows=[window], todo=dict(payload.get("todo", {}), retry_week=window["week"]))
    if index - 1 in checked:
        prior_week = checked[index - 1]["weeks"][0]
        prior = {k: prior_week[k] for k in ("week", "objective", "training_days", "hard_days")}
        span = prior_week["total_m"]
        prior["total_goal_m"] = dict(minimum=span[0], maximum=span[1]) if span else None
        local["previous_goals"] = [prior]
    retry = (instruction + "\n只返回指定窗口的一周。" + str(error)[:180], local)
    check_plan_request(*retry)
    reply = invoke(retry, _raw)
    if reply.get("status") == "insufficient":
        raise InvalidOutline("、".join(validate_weekly_plan(reply, local)["gaps"]))
    items = reply.get("weeks")
    if (reply.get("status") != "draft" or not isinstance(items, list)
            or not all(isinstance(w, dict) and w.get("week") == window["week"] for w in items)):
        raise InvalidOutline("单周重排未返回指定周")
    row = _unique_weeks(items).get(window["week"])
    if row is None:
        raise InvalidOutline("单周重排缺少唯一安排或存在不同的训练处方")
    return row


def _batch(prompts, request, invoke, hits, evidence, *, retry_missing=False):
    """先按周号分离草稿。只有缺周、冲突或结构不可修时才请求单周重排。"""
    payload = request[1]
    windows = payload["windows"]
    raw = invoke(request, _raw)
    rows = raw.get("weeks")
    candidates = _unique_weeks(rows) if raw.get("status") == "draft" and isinstance(rows, list) else {}
    gaps = raw.get("gaps", [])
    valid_gaps = isinstance(gaps, list) and all(isinstance(g, str) and g.strip() for g in gaps)
    if not retry_missing and len(windows) == 1 and raw.get("status") == "insufficient" and valid_gaps and gaps:
        return validate_weekly_plan(dict(status="insufficient", weeks=[], gaps=gaps), payload)
    # 原稿按日历对齐。多周字段共用一次纠错，重排只能替换缺失或结构损坏的单周。
    draft = dict(status="draft", weeks=[candidates.get(w["week"]) for w in windows])
    previous = None
    stopped = {}
    replaced = set()
    checked, failures = _check_weeks(draft, payload)
    for attempt in range(2):
        if not failures:
            break
        fields = {}
        for index, error in failures.items():
            if index in stopped:
                continue
            if error.fields and all(len(p) >= 3 and (p[2] != "purposes" or len(p) >= 5)
                                    for p in error.fields):
                # 每周独立判断是否卡在原值，避免某周没有进展时连带取消其他周的补丁。
                local = {("weeks", index, *p[2:]): hint for p, hint in error.fields.items()}
                try:
                    FieldRepair(draft, InvalidOutline("周目标字段需修正", fields=local)).check_progress(previous)
                    fields.update(local)
                except InvalidOutline as exc:
                    stopped[index] = exc
            elif not attempt:
                replaced.add(index)
                try:
                    draft["weeks"][index] = _replace_week(request, index, error, checked, invoke)
                except (InvalidOutline, ContextLimit) as exc:
                    stopped[index] = exc
        if fields:
            try:
                previous = FieldRepair(draft, InvalidOutline("周目标字段需修正", fields=fields))
                draft = _correct_week(prompts, invoke, previous, payload, hits, evidence)
            except (InvalidOutline, ContextLimit) as exc:
                # 只标记本次补丁覆盖的周。其他周重排后仍有机会修复新发现的字段错误。
                stopped.update({p[1]: exc for p in fields})
        checked, failures = _check_weeks(draft, payload)
        failures.update(stopped)

    # 只修字段仍未通过时，给该周一次单独重排机会。不重复已经重排过的周。
    for index, error in list(failures.items()) if retry_missing else ():
        if index in replaced:
            continue
        try:
            draft["weeks"][index] = _replace_week(request, index, error, checked, invoke)
            verified, errors = _check_weeks(draft, payload)
            if index in verified:
                checked[index] = verified[index]
                failures.pop(index)
            else:
                failures[index] = errors[index]
        except (InvalidOutline, ContextLimit) as exc:
            failures[index] = exc

    result = dict(status="draft", weeks=[], gaps=[])
    for index, window in enumerate(windows):
        if index in failures:
            if result["status"] == "draft":
                result.update(status="insufficient", retained=[])
            result["gaps"].append(f"第{window['week']}周：{failures[index]}")
            continue
        if result["status"] == "draft":
            result["weeks"].extend(checked[index]["weeks"])
            result["gaps"].extend(checked[index]["gaps"])
        else:
            # 不跨过失败周计算相邻变化，后续正确周单独保留。
            result["retained"].extend(checked[index]["weeks"])
    if valid_gaps and raw.get("status") == "draft":
        result["gaps"].extend(checked_notes(gaps, payload["task"].get("entries", [])))
    return result


def _check_cycle(prompts, task, base, goals, invoke, notes, batches):
    """排课前通看全周期。只传阶段、个人摘要和已引用的原则，不重发每周课例。"""
    rows = []
    for index, week in enumerate(goals):
        facts = stage_checks(week, task["entries"], goals[index-1] if index else None)
        if "spaced_hard_days" in facts:
            week["cycle_note"] = "重点日按现有可用日期无法全部隔开，请核对相邻训练与恢复依据。"
        rows.append(dict(week=week["week"], phases=week["phase_ids"], objective=week["objective"],
                         work_m=week["total_goal_m"], days=week["training_days"], hard=week["hard_days"],
                         purposes=[g["purpose"] for g in week["purposes"]], timing=facts,
                         basis=week.get("volume_basis") or week["basis"]))
    # 同批目标在原请求中已一起判断。只有跨批规划需要额外通看一次。
    if batches < 2:
        return
    try:
        request = prompts.prepare("cycle_check", task=task, data=dict(cycle=rows, history_12w=base["history_12w"],
                                  readiness=base["readiness"]), todo={"goal": "核对跨阶段和相邻周变化，只列需要排课时解决的问题。"})
        reply = invoke(request, _raw)
        issues = reply.get("issues")
        if not isinstance(issues, list):
            raise InvalidOutline("缺少全周期检查结果")
        by_week = {w["week"]: w for w in goals}
        for item in issues:
            if (not isinstance(item, dict) or type(item.get("week")) is not int or item["week"] not in by_week
                    or not isinstance(item.get("reason"), str) or not item["reason"].strip()):
                raise InvalidOutline("全周期问题未对应到有效周次")
            week = by_week[item["week"]]
            reason = item["reason"][:240]
            if not week_error(reason, week, task["entries"]):
                week["cycle_note"] = (week.get("cycle_note", "") + reason)[:480]
    except (ContextLimit, InvalidOutline):
        notes.append("跨批趋势未完成模型核对，保留各周计算结果，交给全计划复核。")


def build_weekly_plan(prompts, task, summary, calendar, evidence, invoke, *, discard_failed=None):
    """跨阶段先合并日历。只向后提供上批末周摘要，任何失败都不把半成品标成成功。"""
    windows, calendars = _windows(calendar, task)
    phases = {phase["id"]: phase for phase, _ in calendar}
    reference = _running_reference(summary["weeks"])
    # 高驰整课距离仅作规模参考。只有整周可核实的工作段才能计算正式跑量变化。
    known = []
    for row, week in zip(reference["weeks"], summary["weeks"], strict=True):
        work = week.get("running_volume", {}).get("work", {}).get("range_m")
        row["work_m"] = work[0] if work and work[0] == work[1] else None
        if row["work_m"] is not None and row["complete"]:
            known.append(row["work_m"])
    reference["work_median_m"] = median(known) if known else None
    base = _context(summary, reference)
    base["running_reference"]["recent_work_m"] = [r["work_m"] for r in reference["weeks"]]
    # 排日期在下一步进行。保留赛历、成绩和个人限制，避免每周重复发送时段模板。
    compact_task = {k: v for k, v in task.items() if k in ("today", "events_m", "entries", "focus", "last_date")}
    # 周规划仍需知道能否两练、可用场地等约束，具体时段已折算进窗口。
    compact_task["availability"] = {k: v for k, v in task.get("availability", {}).items()
                                    if k in ("allow_double", "max_days", "venues")}
    for window in windows:
        window["work_only"] = True
        window["available_dates"] = [date.fromordinal(d).isoformat() for d in sorted(calendars[window["week"]])]
        window["race_days"] = race_timing(task["entries"], window["start"], window["end"], window["events_m"])
    goals, sources, notes, problems = [], [], [], []
    batches = 0

    def outcome(status, gaps):
        """保留已验证周次及来源，供预览诊断，不启用训练计划。"""
        week_changes(goals, reference["work_median_m"])
        return dict(status=status, weeks=goals, sources=sources, gaps=gaps, notes=notes,
                    running_reference=reference)

    def scope(window):
        """比赛周、没有可训练日的周与常规训练周分别处理。"""
        return tuple(s["id"] for s in window["stages"]), bool(window["competitions"]), bool(window["max_days"])

    for _, group in groupby(windows, key=scope):
        pending = list(group)
        if not pending[0]["max_days"]:
            for w in pending:
                goals.append(dict(w, training_days=0, hard_days=0, total_goal_m=None, purposes=[],
                                  objective="仅保留赛历或休息", basis="无可训练日期", evidence_ids=[], activity_ids=[],
                                  phase_ids=[s["id"] for s in w["stages"]]))
            continue
        # 合并阶段负荷和训练方法的依据，本步只确认方向与整周规模。
        window = pending[0]
        # 保留通用及本阶段涉及的评估。其他项目只在该阶段实际涉及时加载。
        relevant = [a for a in base["readiness"] if a.get("event_m") in [None, *window["events_m"]]]
        groups = [_load_sources(prompts, window)]
        for stage in window["stages"]:
            queries = [(q["terms"], [q["event_m"]]) for q in phases[stage["id"]]["requests"]
                       if q["event_m"] in stage["events_m"]]
            if queries:
                groups.append(select_sources(prompts, queries))
        hits = merge_sources(groups)
        if not hits:
            problems.extend(f"第{w['week']}周缺少适用的训练依据" for w in pending)
            continue
        while pending:
            number = pending[0]["week"]
            previous = [{k: w[k] for k in ("week", "objective", "training_days", "hard_days", "total_goal_m")}
                        for w in goals[-1:] if w["week"] == number - 1]
            size, selected = min(3, len(pending)), list(hits)
            try:
                request = prompts.prepare("weekly_plan", task=compact_task, hits=selected,
                    todo={"goal": "结合本周原文、历史与阶段制定整周正式跑量和训练方向，各目的具体用量留给每日排课。"},
                    data=dict(base, readiness=relevant, windows=pending[:size], previous_goals=previous))
                evidence.append(list(selected))
                result = _generate(prompts, request, invoke, selected, evidence, keep_partial=True, retry_missing=True)
            except (InvalidOutline, ContextLimit) as exc:
                problems.append(f"第{number}周起：{exc}")
                if discard_failed:
                    discard_failed(number)
                del pending[:size]
                continue
            if result["status"] == "draft":
                notes.extend(f"第{number}周起：{gap}" for gap in result["gaps"])
            aliases = {}
            for source, hit in zip(request[1]["sources"], selected, strict=True):
                name = f"week{number}-{source['id']}"
                aliases[source["id"]] = name
                sources.append(dict(id=name, title=hit["title"], locator=hit["locator"], chunk_id=hit["id"],
                                    document_version=hit["document_version"], content_hash=hit["content_hash"]))
            scopes = {s["id"]: s["allowed_events_m"] for s in request[1]["sources"]}
            retained = []
            for index, row in enumerate([*result["weeks"], *result.get("retained", [])]):
                w = next(w for w in pending[:size] if w["week"] == row["week"])
                # 通用目的保持空项目。每日检索只在其周依据实际支持的范围内找具体课例。
                for item in [row, *row["purposes"]]:
                    if item.get("events_m") == []:
                        item["eligible_events_m"] = [e for e in w["events_m"]
                                                     if any(e in scopes[k] for k in item["evidence_ids"])]
                    item["evidence_ids"] = [aliases[k] for k in dict.fromkeys(item["evidence_ids"])]
                if row.get("volume_basis"):
                    basis = row["volume_basis"]
                    basis["source_id"] = aliases[basis["source_id"]]
                # 保留原始依据供排课核对，不传递第二套目的用量。
                row.pop("auxiliary_m", None)
                for goal in row["purposes"]:
                    goal.pop("amount", None)
                meters = row.pop("total_m")
                row["total_goal_m"] = dict(minimum=meters[0], maximum=meters[1]) if meters else None
                destination = retained if index >= len(result["weeks"]) else goals
                destination.append({**w, **row})
            if result["status"] != "draft":
                # 保留同一批中通过检查的后续周，缺口不阻塞下一批。
                goals.extend(retained)
                problems.extend(result["gaps"] or [f"第{number}周起有未完成的目标"])
                if discard_failed:
                    discard_failed(number)
            batches += 1
            del pending[:size]
    if problems:
        return outcome("insufficient", problems)
    result = outcome("draft", [])
    _check_cycle(prompts, compact_task, base, goals, invoke, notes, batches)
    return result
