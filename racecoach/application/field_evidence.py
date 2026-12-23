"""生成阶段的字段补查。只查报缺的训练目的，新增来源沿用原编号体系。"""

from copy import deepcopy
from itertools import zip_longest

from racecoach.application.chat_context import ContextLimit, check_plan_request
from racecoach.application import training_plan
from racecoach.domain.knowledge import MAX_QUERIES
from racecoach.domain.plan_outline import InvalidOutline, source_events
from racecoach.storage.knowledge_search import MAX_HITS


def supplement(prompts, fix, patch, payload, answer, hits, evidence):
    """每批仅补查一次。按错误路径确定项目和目的，不用模型传来的项目扩大范围。"""
    fields = answer.get("fields")
    if not isinstance(fields, list) or not fields or any(
            not isinstance(f, str) or f not in patch.locations or patch.locations[f][1] for f in fields):
        raise InvalidOutline("缺少可定位的补查字段")
    daily = payload["stage"] == "daily_plan"
    goals = {g["id"]: g for g in payload["week_goal"]["purposes"]} if daily else {}
    events, terms, targets = set(), [], {}
    allowed = set(payload["task"]["events_m"])
    for field in fields:
        path = patch.locations[field][0]
        if daily:
            row = patch.draft["sessions"][path[1]]
            blocks = [row["blocks"][path[3]]] if path[2] == "blocks" and len(path) >= 5 else row.get("blocks", [])
            pairs = [(goals.get(str(b.get("goal_id"))), [b.get("event_m") or row.get("event_m")])
                     for b in blocks if isinstance(b, dict)]
        else:
            week = patch.draft["weeks"][path[1]]
            row = week["purposes"][path[3]] if path[2] == "purposes" and len(path) >= 5 else week
            pairs = [(row, payload["windows"][path[1]]["events_m"])]
        for goal, scope in pairs:
            if not goal:
                continue
            declared = goal.get("events_m", scope)
            if not daily and declared == []:
                # 空数组是通用目的。补查仍由本周范围和授权共同约束。
                declared = scope
            if not isinstance(declared, list):
                continue
            for event in scope:
                if type(event) is int and event in allowed and event in declared:
                    events.add(event)
                    if daily:
                        targets.setdefault(goal["id"], set()).add(event)
                    purpose = goal.get("purpose") or goal.get("objective")
                    if isinstance(purpose, str):
                        terms.append(f"{event}米 {purpose[:50]}")
    if not events or not terms:
        raise InvalidOutline("无法确定缺少依据的项目和训练目的")
    # 兼容旧版 knowledge_gap，恢复等问题可由模型提供更准确的教材术语。
    extra = answer.get("terms", [])
    if not isinstance(extra, list) or any(not isinstance(t, str) or not t.strip() or len(t) > 60 for t in extra):
        raise InvalidOutline("补查词应为简短的训练术语")
    queries = list(dict.fromkeys([*extra[:2], *terms]))
    if any("\x00" in q for q in queries):
        raise InvalidOutline("补查词包含无效字符")
    events = sorted(events)
    results = prompts.search(queries[:MAX_QUERIES], events)["data"]["hits"]
    existing = {h["id"] for h in hits}
    found = {h["id"]: h for h in results if h["id"] not in existing and source_events(h, events)}
    if not found:
        raise InvalidOutline("补查未发现新的适用原文：" + str(answer.get("reason", ""))[:140])

    # 再读排课权限和版本；只把实际装入本次纠错请求的片段加入后续校验清单。
    instruction, context = deepcopy(fix)
    original = context["sources"]
    context["sources"] = []
    instruction += "\n已完成唯一一次补查。报缺字段须引用新增原文，仍不足返回 knowledge_gap。"
    instruction += "修复来源字段直接填写新编号，其他字段在 basis 按字段列出 evidence_ids 和 reason。"
    additions = []
    prefix = "D" if daily else "V"
    checked = training_plan._sources(prompts.db_path, "plan", events, list(found.values()))
    # 优先保留每个项目至少一段新原文，然后交替放入旧依据，避免八条新结果挤掉原课例。
    groups = [[h for h in checked if source_events(h, [event])] for event in events]
    candidates = training_plan.merge_sources(groups)
    context["supplement_ids"] = []
    for hit, old in zip_longest(candidates, original):
        if hit and len(context["sources"]) < MAX_HITS:
            alias = prefix + str(len(hits) + len(additions) + 1)
            record = dict(id=alias, allowed_events_m=source_events(hit, events), excerpt=hit["excerpt"])
            context["sources"].append(record)
            context["supplement_ids"].append(alias)
            additions.append(found[hit["id"]])
        if old and additions and len(context["sources"]) < MAX_HITS:
            context["sources"].append(old)
    check_plan_request(instruction, context)
    if not additions:
        raise ContextLimit("补查原文超出纠错容量")
    new = [s for s in context["sources"] if s["id"] in context["supplement_ids"]]
    hits.extend(additions)
    evidence.append(additions)
    payload["sources"].extend(new)
    for key, scope in targets.items():
        goal = goals[key]
        for source in new:
            for event in scope.intersection(source["allowed_events_m"]):
                if source["id"] not in goal["source_ids"]:
                    goal["source_ids"].append(source["id"])
                goal.setdefault("refs_by_event", {}).setdefault(str(event), []).append(source["id"])
    return instruction, context


def verify_supplement(fields, patch, values, answer, corrected, context, daily):
    """新增依据须真实用于缺失字段。恢复等辅助依据随整课保存，不替换原课例。"""
    sources = {s["id"]: s["allowed_events_m"] for s in context["sources"]}
    for name in fields:
        path = patch.locations[name][0]
        if path[-1] in ("source_id", "evidence_ids"):
            refs = [values[name]] if path[-1] == "source_id" else values[name]
        else:
            basis = answer.get("basis")
            item = basis.get(name) if isinstance(basis, dict) else None
            if not isinstance(item, dict) or not isinstance(item.get("reason"), str) or not item["reason"].strip():
                raise InvalidOutline(f"{name} 缺少补查依据说明")
            refs = item.get("evidence_ids")
        if (not isinstance(refs, list) or not all(isinstance(k, str) and k in sources for k in refs)
                or not set(refs).intersection(context["supplement_ids"])):
            raise InvalidOutline(f"{name} 未引用适用的补查原文")
        if daily:
            row = corrected["sessions"][path[1]]
            event = row.get("event_m")
            if path[2] == "blocks" and len(path) >= 5:
                event = row["blocks"][path[3]].get("event_m") or event
            if any(event not in sources[k] for k in refs):
                raise InvalidOutline("补查原文与练习项目不符")
        else:
            row = corrected["weeks"][path[1]]
            if path[2] == "purposes" and len(path) >= 5:
                row = row["purposes"][path[3]]
        if path[-1] not in ("source_id", "evidence_ids"):
            old = row.get("evidence_ids")
            if not isinstance(old, list):
                raise InvalidOutline("缺少原始引用清单")
            row["evidence_ids"] = old + [k for k in refs if k not in old]
