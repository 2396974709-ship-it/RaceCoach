"""组织全周期和局部专业复核，合并同一轮修改并按原始输入重新检查。"""

import json
from hashlib import sha256

from racecoach.domain.daily_fields import block_sources
from racecoach.application.chat_context import ContextLimit
from racecoach.adapters.chat_model import ChatModelError
from racecoach.application.plan_recheck import recheck
from racecoach.domain.plan_evaluation import (EDITABLE, apply_changes, checked_changes, checked_review,
                                             objects, signals, weekly_issues)
from racecoach.domain.plan_facts import stage_checks
from racecoach.domain.running_volume import weekly_balance
from racecoach.domain.plan_outline import InvalidOutline, source_events
from racecoach.storage.knowledge_search import MAX_HITS


def _pick(row, *keys):
    """只保留指定字段，避免向模型发送无关明细。"""
    return {k: row[k] for k in keys if k in row}


def _digest(value):
    """只在当前预览内识别相同请求和重复草稿，不跨用户复用。"""
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _timeline(rows):
    """相邻课只带时间、类型和重点标志，不携带整堂训练。"""
    return [_pick(r, "id", "date", "start", "duration_s", "kind", "high_intensity", "purpose", "event_m")
            for r in rows]


def _week_sessions(schedule, number):
    """仅传当前周逐日处方。省略原文与推导长文，保留恢复、强度、估距和动作负重。"""
    rows = [s for s in schedule["sessions"] if s["week"] == number]
    days = _timeline(rows)
    for day, row in zip(days, rows):
        day.update(_pick(row, "warmup_run_m", "cooldown_run_m"))
        if row.get("blocks"):
            day["blocks"] = [_pick(b, "goal_id", "type", "purpose", "subpurpose", "exercise", "exercise_name",
                                   "sets", "reps_per_set", "distance_m", "duration_s", "estimated_m", "pace_source",
                                   "target", "unit", "amount", "intensity", "weight_kg", "percent_1rm",
                                   "rest_s", "between_reps", "between_sets", "after_block") for b in row["blocks"]]
    return days


def _overview(plan, weekly, schedule):
    """每批都能看到全部阶段和周趋势，重点日按日期列出，不以小计代替总量。"""
    summaries = []
    for w, c in zip(weekly["weeks"], schedule["checks"], strict=True):
        goal = w["total_goal_m"]
        summaries.append([w["week"], w["start"], w["training_days"], c["training_days"],
                          w["hard_days"], c["hard_days"], [goal["minimum"], goal["maximum"]] if goal else None,
                          c.get("total", {}).get("range_m"), c.get("total", {}).get("known_range"), c["total_status"],
                          [p["goal_id"] for p in c["purposes"] if p["status"] in ("missing", "above", "below")]])
    return dict(outline=[_pick(p, "id", "start", "end", "events_m", "objective", "load_strategy")
                         for p in plan["phases"]],
                week_summaries=dict(columns=["week", "start", "days_goal", "days", "hard_goal", "hard",
                                             "goal_m", "actual_m", "known_subtotal_m", "status", "deviations"], rows=summaries))


def _display(row):
    """展示课次和稳定工作段编号，不将编号写入可执行的训练字段。"""
    if not row.get("blocks"):
        return row
    # 复核只需要估距范围与来源，避免将内部米速数组重复发给模型。
    blocks = [dict(b, block_id=f"{row['id']}.B{i}") for i, b in enumerate(row["blocks"], 1)]
    for block in blocks:
        if "estimated_m" in block:
            block.pop("estimated_speed_mps", None)
    return dict(row, blocks=blocks)


class PlanEvaluation:
    """一个实例只处理一份草稿。缓存只在该任务中生效，任何输入变化都会重新复核。"""

    def __init__(self, prompts, task, summary, inputs, history, evidence, review_evidence, invoke, outline_hits):
        """保留授权来源和校验条件。复核补查和生成资料分别复查权限。"""
        self.prompts, self.invoke = prompts, invoke
        self.task = _pick(task, "events_m", "focus", "entries", "timezone")
        self.permissions = _pick(task.get("availability", {}), "allow_double", "max_days", "venues")
        self.summary, self.inputs, self.history = summary, inputs, history
        self.evidence, self.review_evidence = evidence, review_evidence
        self.catalog = {h["id"]: h for group in evidence for h in group}
        self.aliases = {f"K{i}": h["id"] for i, h in enumerate(outline_hits, 1)}
        self.searches, self.reviews, self.ids = {}, {}, {}
        for payload in inputs.values():
            self.aliases.update({k: s["chunk_id"] for k, s in payload.get("_catalog", {}).items()})
        self.current_refs = {}
        self.partial_issues = []
        self.log, self.changes, self.supplements = [], [], []

    def _search(self, terms, events):
        """根据实际阶段、训练目的和恢复情形补查，复用同一任务内的相同查询。"""
        key = tuple(terms), tuple(events)
        if key not in self.searches:
            hits = self.prompts.search(terms, events, review=True)["data"]["hits"]
            self.searches[key] = [h for h in hits if source_events(h, events)]
        return self.searches[key]

    def _data(self, stage, keys):
        """阶段看趋势，周看本周逐日处方，课次核对具体依据和相邻安排。"""
        plan, weekly, schedule = self.current
        required = list(keys)
        targets = {k: self.index[k][0] for k in keys}
        rows = [self.index[k][1] for k in keys]
        checks = dict(required_ids=required, targets=targets)
        if stage == "review_overview":
            checks.update(self.facts)
            checks["details"] = []
            for key, row in zip(keys, rows):
                detail = _pick(row, "objective", "basis", "transition_criteria", "selection_reason", "evidence_ids")
                if "week" in row:
                    c = self.checks[row["week"]]
                    prior = weekly["weeks"][row["week"]-2] if row["week"] > 1 else None
                    if row.get("work_only"):
                        detail.update(work_only=True, original_estimate=row.get("original_estimate"),
                                      cycle_note=row.get("cycle_note"))
                    else:
                        detail["balance"] = weekly_balance(row)
                    detail.update(volume_basis=row.get("volume_basis"),
                                  changes=row.get("changes"), total_goal_m=row.get("total_goal_m"))
                    detail["days"] = _week_sessions(schedule, row["week"])
                    detail["timing"] = stage_checks(row, self.task["entries"], prior)
                    detail["purposes"] = [[g["id"], g["purpose"], g["role"], g["days"], g.get("amount")]
                                          for g in row["purposes"]]
                    detail["actual"] = [[g["goal_id"], g["days"], g["actual"], g.get("known_range"), g["status"], g.get("unit")] for g in c["purposes"]]
                checks["details"].append(dict(detail, id=key))
            history = self.summary["history_12w"]
            return dict(self.overview, checks=checks, athlete=self.summary["athlete"],
                        history_12w=[_pick(w, "start", "meters", "basis", "complete", "training_days", "high", "known", "total") for w in history["weeks"]])
        for row in rows:
            for i in range(len(row.get("blocks", []))):
                key = f"{row['id']}.B{i+1}"
                targets[key] = self.index[key][0]
        numbers = {r["week"] for r in rows}
        weeks = [w for w in weekly["weeks"] if w["week"] in numbers]
        goals = [dict(week=w["week"], objective=w["objective"],
                      purposes=[_pick(g, "id", "purpose", "intensity", "recovery", "amount") for g in w["purposes"]])
                 for w in weeks]
        checks["availability"] = self.permissions
        checks["weeks"] = [_pick(self.checks[n], "week", "flags", "total_status", "model_notes") for n in sorted(numbers)]
        selected = {a for w in weeks for a in w.get("activity_ids", [])}
        history = [a for a in self.summary["recent_training"]["key"] if a["id"] in selected]
        return dict(checks=checks, phase=[p for p in self.overview["outline"] if any(p["id"] in w["phase_ids"] for w in weeks)],
                    personal_basis=dict(athlete=self.summary["athlete"], activities=history), week_goals=goals,
                    sessions=[_display(r) for r in rows], neighbors=self._neighbors(keys))

    def _neighbors(self, keys):
        """保留批次前后各两条记录，跨周也不截断。"""
        rows = self.current[2]["sessions"]
        positions = [i for i, row in enumerate(rows) if row["id"] in keys]
        if not positions:
            return []
        return _timeline(rows[max(0, min(positions)-2):min(positions)] + rows[max(positions)+1:max(positions)+3])

    def _gap(self, keys, reason):
        """单独记录未完成的对象，不算通过，也不据此改写训练。"""
        self.gaps.update(dict.fromkeys(keys, reason))
        return []

    def _batch(self, stage, keys):
        """资料或容量不足先拆批，单项仍然不足只标记当前对象。"""
        if not keys:
            raise InvalidOutline("缺少待复核的计划内容")
        data = self._data(stage, keys)
        refs, groups = {}, []
        for key in keys:
            meta, row = self.index[key]
            events = meta["events_m"]
            # 复查只带当前版本采用的依据，不发送上轮意见、修改理由或通过结论。
            for target in [key, *(f"{key}.B{i+1}" for i in range(len(row.get("blocks", []))))]:
                for ref in self.current_refs.get(target, []):
                    refs[ref] = ref
            aliases = list(row.get("evidence_ids", []))
            for g in row.get("purposes", []):
                aliases.extend(g["evidence_ids"])
            for alias in aliases:
                if alias not in self.aliases or self.aliases[alias] not in self.catalog:
                    raise InvalidOutline("无法定位生成时的原文 " + alias)
                refs[alias] = self.aliases[alias]
            # 搜索为空时只复用该对象自己的原文。prepare 会重新核对复核权限和版本。
            original = [self.catalog[refs[a]] for a in aliases]
            if meta["scope"] == "session":
                if row["kind"] != "training":
                    continue
                for b in row["blocks"]:
                    # 复合目的可能不含教材术语；同时采用周规划的具体训练方法补查。
                    week = self.current[1]["weeks"][row["week"]-1]
                    goal = next(g for g in week["purposes"] if g["id"] == b["goal_id"])
                    events = [b["event_m"]]
                    terms = [b["purpose"][:60], *goal["terms"][:2], "恢复", "训练负荷"]
                    found = self._search(list(dict.fromkeys(terms)), events)
                    if not found:
                        found = self._search(["训练负荷", "恢复", "训练强度"], events)
                    if not found:
                        found = [h for h in original if h["id"] in {refs.get(k) for k in block_sources(b)}
                                 and source_events(h, events)]
                    groups.append(found)
            else:
                found = self._search([row["objective"][:60], "周期安排", "负荷递进", "赛前减量", "恢复"], events)
                groups.append(found or [h for h in original if source_events(h, events)])
        primary = [self.catalog[k] for k in dict.fromkeys(refs.values())]
        if not groups:
            groups.append(self._search(["比赛恢复", "休息"], self.task["events_m"]))
        if not all(groups):
            if len(keys) == 1:
                return self._gap(keys, "缺少适用的复核资料")
            return self._split(stage, keys)
        # 优先采用多个问题都命中的前列原文，避免相同依据反复占位。
        fresh = {}
        for group in groups:
            candidates = [h for h in group if h["id"] not in refs.values()] or group
            choice = next((h for h in candidates[:3] if h["id"] in fresh), candidates[0])
            fresh[choice["id"]] = choice
        # 原文与补查命中相同，只保留原文身份，不把一次引用算作两份独立支持。
        fresh = [h for h in fresh.values() if h["id"] not in refs.values()]
        # 先保证原引用和每个问题至少一条补查，再尝试增加不同来源。
        ids = {h["id"] for h in primary + fresh}
        if len(ids) <= MAX_HITS or len(keys) == 1:
            data["checks"]["aliases"] = refs
            try:
                req = self.prompts.prepare(stage, task=self.task, data=data, hits=primary, independent=fresh,
                    todo={"goal": "独立复核 checks.required_ids 中每个对象，只报告本批问题。"})
            except ContextLimit:
                pass
            else:
                token = _digest(req)
                for hit in fresh:
                    self.catalog.setdefault(hit["id"], hit)
                if token not in self.reviews:
                    self.review_evidence.append(primary + fresh)
                    try:
                        self.reviews[token] = self.invoke(req, checked_review)
                    except InvalidOutline as exc:
                        # 格式修复已用尽时隔离该批，绝不采用越权意见。网络和授权异常仍向外传递。
                        self.reviews[token] = dict(status="insufficient", reason=str(exc))
                if self.reviews[token].get("status") == "insufficient":
                    if len(keys) > 1:
                        return self._split(stage, keys)
                    return self._gap(keys, self.reviews[token]["reason"])
                self.covered.extend(self.reviews[token]["checked_ids"])
                self.partial_issues.extend(self.reviews[token]["issues"])
                # 后续会合并其他批次，不能把问题追加到缓存本身。
                return list(self.reviews[token]["issues"])
        if len(keys) == 1:
            return self._gap(keys, "必要复核资料超出容量")
        return self._split(stage, keys)

    def _split(self, stage, keys):
        """先在周边界拆分。调用方已排除单对象，每次必然缩小范围。"""
        boundaries = [i for i in range(1, len(keys))
                      if self.index[keys[i-1]][0]["week"] != self.index[keys[i]][0]["week"]]
        mid = min(boundaries, key=lambda i: abs(i-len(keys)/2)) if boundaries else len(keys)//2
        return self._batch(stage, keys[:mid]) + self._batch(stage, keys[mid:])

    def _evaluate(self):
        """先查全周期再核对每三周的具体课，最后合并同一问题。"""
        plan, weekly, schedule = self.current
        self.index = objects(*self.current)
        self.checks = {c["week"]: c for c in schedule["checks"]}
        self.overview = _overview(*self.current)
        self.facts = signals(schedule)
        self.covered = []
        overall = [k for k, (m, _) in self.index.items() if m["scope"] in ("phase", "week")]
        phase_ids = [p["id"] for p in plan["phases"]]
        # 先保留整份课表的计算结果。模型漏报或中途断线也不会丢掉已确定的问题。
        issues = [issue for week in weekly["weeks"] for issue in weekly_issues(week, self.checks[week["week"]])]
        self.partial_issues.extend(issues)
        issues += self._batch("review_overview", phase_ids)
        issues += self._batch("review_overview", overall[len(phase_ids):])
        sessions = schedule["sessions"]
        for start in range(1, len(weekly["weeks"])+1, 3):
            keys = [r["id"] for r in sessions if start <= r["week"] < start+3]
            issues += self._batch("review_sessions", keys)
        expected = overall + [r["id"] for r in sessions]
        if sorted(expected) != sorted([*self.covered, *self.gaps]):
            raise InvalidOutline("未覆盖全部计划对象")
        unique = {}
        for issue in issues:
            key = (issue["scope"], tuple(sorted(issue["target_ids"])), issue["fact"].strip())
            number = self.ids.setdefault(key, f"I{len(self.ids)+1}")
            if number not in unique or issue["level"] == "error":
                unique[number] = dict(issue, id=number)
        return list(unique.values())

    def _editable(self, issue):
        """周问题可调整本周训练和休息，具体课问题只开放对应课或工作段。"""
        keys = []
        for key in issue["target_ids"]:
            meta, row = self.index[key]
            if meta["scope"] != "session" or row["kind"] in ("training", "rest"):
                keys.append(key)
            if meta["scope"] == "week":
                keys.extend(s["id"] for s in self.current[2]["sessions"]
                            if s["week"] == row["week"] and s["kind"] in ("training", "rest"))
            if meta["scope"] == "session":
                keys.extend(f"{key}.B{i}" for i in range(1, len(row.get("blocks", []))+1))
        return sorted(set(keys))

    def _revision(self, data, hits):
        """先独立判断能否修改。每批只允许一次按需补查，不递归调用模型。"""
        draft = data["draft"]
        for attempt in range(2):
            # 已选中的补查资料必须与编号一起保留，超限时由外层保留待核对的完整草稿。
            req = self.prompts.prepare("amend", task=self.task, hits=hits, data=data,
                                       todo={"goal": "独立推导修改方案，依据不足时按约定请求补查。"})
            if attempt:
                self.supplements.extend(hits[-len(draft["supplement"]["source_ids"]):])
            self.evidence.append(hits)
            result = self.invoke(req, checked_changes)
            if result["status"] == "unresolved":
                raise InvalidOutline(result["reason"])
            if result["status"] == "revised":
                return result["changes"]
            if attempt:
                raise InvalidOutline("补查后仍缺依据，" + result["reason"])

            # 只按错误所在项目查询，沿用制定计划的授权与核实要求。
            events = sorted({event for i in data["issues"] if i["id"] in result["issue_ids"]
                             for key in i["target_ids"] for event in draft["targets"][key]["events_m"]})
            available = MAX_HITS  # 单次补查上限，完整请求仍受上下文预算约束。
            found = self.prompts.search(result["terms"], events)["data"]["hits"]
            existing = {h["id"] for h in hits}
            extra = {h["id"]: h for h in found if h["id"] not in existing and source_events(h, events)}
            additions = list(extra.values())[:available]
            info = _pick(result, "issue_ids", "reason", "terms")
            info["source_ids"] = [h["id"] for h in additions]
            self.log[-1].setdefault("searches", []).append(info)
            if not additions:
                raise InvalidOutline("补查未找到新的适用原文，" + result["reason"])
            draft["supplement"] = info
            for hit in additions:
                self.catalog.setdefault(hit["id"], hit)
            hits = hits + additions

    def _amend(self, errors):
        """按相交的修改范围合并问题，同轮所有补丁验证后才一起提交。"""
        groups = []
        for issue in errors:
            keys = self._editable(issue)
            if not keys:
                self.gaps[issue["id"]] = "问题涉及只读的比赛或禁练日，需要重新规划"
                continue
            batch = [dict(issue, editable_ids=keys)]
            for other in groups[:]:
                # 课次问题和工作段问题可能操作同一堂课，必须放在同一批。
                related = {k.split(".")[0] for k in keys}
                if any(k.split(".")[0] in related for i in other for k in i["editable_ids"]):
                    groups.remove(other)
                    batch.extend(other)
            groups.append(batch)
        changes = []
        for batch in groups:
            keys = sorted({k for i in batch for k in i["editable_ids"]})
            targets = {k: self.index[k][0] for k in keys}
            dates = sorted({k.split(".")[0] for k in keys if targets[k]["scope"] in ("session", "block")})
            numbers = {m["week"] for m in targets.values() if m["week"]}
            items = {}
            for k in keys:
                meta, row = self.index[k]
                if meta["scope"] == "week":
                    items[k] = _pick(row, "objective", "basis", "training_days", "hard_days", "total_goal_m",
                                     "max_days", "changes", "volume_basis", "evidence_ids")
                    if row.get("work_only"):
                        items[k].update(work_only=True, original_estimate=row.get("original_estimate"),
                                        actual=self.checks[row["week"]]["purposes"])
                    else:
                        items[k]["balance"] = weekly_balance(row)
                elif meta["scope"] == "session" and row["week"] in numbers and f"W{row['week']}" in keys:
                    # 周级修正需要看到实际练习量，不能仅凭课程标题删课。
                    items[k] = dict(_timeline([row])[0], **_pick(row, "warmup_run_m", "cooldown_run_m"), blocks=[
                        _pick(b, "block_id", "goal_id", "sets", "reps_per_set", "distance_m", "duration_s",
                              "estimated_m", "between_reps", "between_sets", "after_block",
                              "amount", "unit", "source_id", "support_ids", "example_ref") for b in _display(row).get("blocks", [])])
                elif meta["scope"] != "block" or k.split(".")[0] not in keys:
                    items[k] = _display(row)
            refs = list(dict.fromkeys(k for issue in batch for k in issue["evidence_ids"]))
            # 计算得出的差异本身没有教材编号。集中修改仍须看到原周目标与各目的的资料。
            for key in keys:
                meta, row = self.index[key]
                if meta["scope"] == "week":
                    for item in [row, *row["purposes"]]:
                        for alias in item.get("evidence_ids", []):
                            source = self.aliases[alias]
                            if source not in refs:
                                refs.append(source)
            hits = [self.catalog[k] for k in refs]
            # 即使曾获复核权限，也必须重新核对是否有用于制定计划的权限。
            draft = dict(status="draft", targets=targets, items=items, allowed_fields={
                scope: sorted(EDITABLE[scope]) for scope in {m["scope"] for m in targets.values()}},
                weeks=[dict(week=n, slots=self.inputs[n]["batch"]["slots"],
                            goals=[dict(_pick(g, "id", "purpose", "kind", "events_m", "source_ids", "support_ids"),
                                        **_pick(current, "days", "amount", "intensity", "evidence_ids"))
                                   for g in self.inputs[n]["week_goal"]["purposes"]
                                   for current in self.index[f"W{n}"][1]["purposes"] if current["id"] == g["id"]])
                       for n in sorted(numbers) if n in self.inputs])
            # 只允许修改某个工作段时，也要知道它属于哪天、整堂课有多长。父课仍然只读。
            if "week" in draft["allowed_fields"] and any(
                    self.index[f"W{n}"][1].get("work_only") for n in numbers):
                draft["allowed_fields"]["week"].remove("purpose_m")
            draft["parent_sessions"] = {k: _pick(self.index[k][1], "date", "start", "duration_s", "purpose",
                                                 "phase_id", "high_intensity") for k in dates if k not in keys}
            draft["availability"] = self.permissions
            # 修订必须能看到被改课程当前的原文，而非仅看到问题说明。
            for key in dates:
                # 周级调整只带问题涉及的原文，避免把一周所有未出错的课例重复发送。
                if not any(key == target.split(".")[0] for issue in batch for target in issue["target_ids"]):
                    continue
                for alias in self.index[key][1].get("evidence_ids", []):
                    original = self.aliases[alias]
                    if original not in refs:
                        hits.append(self.catalog[original])
                        refs.append(original)
            draft["aliases"] = {k: v for k, v in self.aliases.items() if v in refs}
            draft["context"] = [w for w in self.overview["week_summaries"]["rows"]
                                if any(abs(w[0]-n) <= 1 for n in numbers)]
            draft["columns"] = self.overview["week_summaries"]["columns"]
            activities = {a for w in self.current[1]["weeks"] if w["week"] in numbers
                          for a in w.get("activity_ids", [])}
            data = dict(draft=draft, issues=batch, editable_ids=keys, neighbors=self._neighbors(dates),
                        previous_changes=[c for c in self.changes if c["target_id"] in keys],
                        personal_basis=dict(athlete=self.summary["athlete"],
                                            activities=[a for a in self.summary["recent_training"]["key"]
                                                        if a["id"] in activities],
                                            history_median_m=self.current[1]["running_reference"].get("observed_median_m"),
                                            recent_weeks=[_pick(w, "start", "meters", "basis", "running_days",
                                                                "training_days", "high", "known", "total", "complete")
                                                          for w in self.current[1]["running_reference"].get("weeks", [])]))
            try:
                proposed = self._revision(data, hits)
                # 不相交的问题组各自试算，失败不污染原课表。合并后还要整份重验。
                if len(groups) > 1:
                    trial = apply_changes(*self.current, proposed)
                    recheck(trial, self.inputs, self.history, self.task["timezone"], self.task["entries"])
                changes.extend(proposed)
            except (InvalidOutline, ContextLimit) as exc:
                self.gaps.update({issue["id"]: str(exc) for issue in batch})
        return changes

    def run(self, plan, weekly, schedule):
        """最多修改两轮。保留最后一份完整合法草稿和处理记录，未通过时禁止作为已核准结果。"""
        if (any(section.get("status") != "draft" for section in (plan, weekly, schedule))
                or not plan.get("phases") or not weekly.get("weeks") or not schedule.get("sessions")):
            raise InvalidOutline("仅允许复核未启用的完整草稿")
        interrupted = False
        self.current = (plan, weekly, dict(schedule))
        self.covered = []
        self.aliases.update({s["id"]: s["chunk_id"] for section in (weekly, schedule) for s in section["sources"]})
        def signature(candidate):
            """只比原始目标与课表，忽略复算统计或说明顺序导致的表面差异。"""
            outline, goals, draft = candidate
            return _digest([outline["phases"], goals["weeks"], draft["sessions"]])

        seen = {signature(self.current)}
        issues, reason, status = [], None, "unresolved"
        try:
            for turn in range(3):
                # 已修改的上一版意见不能冒充当前版本的结论。中途失败仅保留本轮已核实的问题。
                self.partial_issues, self.covered, self.gaps = [], [], {}
                issues = self.partial_issues
                issues = self._evaluate()
                self.log.append(dict(round=turn, checked_ids=self.covered, gaps=self.gaps, issues=issues, signals=self.facts))
                errors = [i for i in issues if i["level"] == "error"]
                if not errors:
                    if self.gaps:
                        reason = "待核实 " + "；".join(f"{k} {v}" for k, v in self.gaps.items())[:500]
                    else:
                        status = "pass"
                    break
                if turn == 2:
                    reason = "两轮修改后仍有必要问题"
                    break
                changes = self._amend(errors)
                if not changes:
                    reason = "未得到可验证的修改：" + "；".join(dict.fromkeys(self.gaps.values()))[:500]
                    break
                candidate = apply_changes(*self.current, changes)
                recheck(candidate, self.inputs, self.history, self.task["timezone"], self.task["entries"])
                token = signature(candidate)
                if token in seen or any(c in self.changes for c in changes):
                    raise InvalidOutline("修改重复，停止继续请求")
                seen.add(token)
                # 仅在校验通过后记录修改前的对象，便于追查改成休息前的完整课程。
                self.log[-1]["before"] = {c["target_id"]: self.index[c["target_id"]][1] for c in changes}
                self.log[-1]["changes"] = changes
                # 整课重排后，原段序号已经失效，不能把旧修改依据交给新段。
                for c in changes:
                    if "blocks" in c["fields"] or c["fields"].get("kind") == "rest":
                        prefix = c["target_id"] + ".B"
                        self.current_refs = {k: v for k, v in self.current_refs.items() if not k.startswith(prefix)}
                    self.current_refs[c["target_id"]] = c["evidence_ids"]
                self.changes.extend(changes)
                self.current = candidate
        except (InvalidOutline, ContextLimit) as exc:
            reason = str(exc)
        except ChatModelError as exc:
            interrupted = True
            # 只向界面提供适合展示的错误信息，不转发供应商响应正文。
            reason = exc.help_text or "模型未完成本次复核，无法确认计划是否可用。"
        self.current[2]["review_status"] = status
        # 保留实际用过的资料定位，不输出原文和未选中的搜索结果。
        sources = {h["id"]: _pick(h, "id", "title", "locator", "version", "document_version", "scope")
                   for group in [*self.review_evidence, self.supplements] for h in group}
        report = dict(status=status, issues=issues, reason=reason, rounds=self.log, sources=list(sources.values()),
                      modifications=len([r for r in self.log if r.get("changes")]),
                      signals=signals(self.current[2]), checked_ids=self.covered)
        if self.gaps:
            report["gaps"] = self.gaps
        if interrupted:
            report["interrupted"] = True
        return (*self.current, report)
