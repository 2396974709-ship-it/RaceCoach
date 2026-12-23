"""训练计划的 Skill 入口。按步骤准备模型指令和输入，不在加载时调用模型或写入计划。"""

import logging
import re
from pathlib import Path

from racecoach.application.chat_context import check_plan_request
from racecoach.application.plan_steps import PLAN_STEPS
from racecoach.application.skills import SkillCatalog, SkillError, training_knowledge
from racecoach.domain.plan_outline import source_events
from racecoach.domain.knowledge_tags import RELATED, query_tags
from racecoach.domain.knowledge import EVENTS, EVENT_GROUPS, normalize_search_text
from racecoach.storage.database import connect
from racecoach.storage.knowledge_search import MAX_HITS, checked_knowledge, search_knowledge

_LOG = logging.getLogger(__name__)

# 每步从已授权的数据中只取本步字段。任务板和约束每次重新提供，历史消息不随步骤传递。
_FIELDS = {
    **{key: step.fields for key, step in PLAN_STEPS.items()},
    "retrieval": ("athlete", "question"),
    "select": ("athlete", "weeks", "activities"),
    "assess": ("athlete", "weeks", "recent_training"),
    "recent": ("activities",),
    "outline": ("athlete", "weeks", "activities", "recent_training", "readiness"),
    "weekly_overview": ("athlete", "readiness", "weeks", "windows", "history_12w",
                        "running_reference", "previous_goals"),
    "reconcile": ("conflict", "goal", "options", "targets", "neighbors", "windows", "prior", "prior_m", "distance_plan",
                  "running_reference", "athlete", "notes", "constraints"),
    "weekly_load": ("overall_goals", "recent_training", "athlete", "weeks", "readiness", "phase", "windows", "previous_targets", "next_objective",
                    "source_topics", "running_reference", "history_12w", "output_fields"),
    "schedule": ("weekly_target", "athlete", "recent_training", "readiness", "weeks", "phase", "batch", "neighbors"),
    "review": ("athlete", "recent_training", "plan", "checks"),
    "revise": ("draft", "issues", "editable_ids", "neighbors"),
}
_DEFAULTS = {
    **{key: step.topics for key, step in PLAN_STEPS.items()},
    "select": (), "assess": ("training-load", "recovery"),
    "retrieval": (), "recent": (),
    "outline": ("periodization", "training-load"),
    "weekly_overview": ("training-load", "recovery", "periodization"),
    "weekly_load": ("training-load", "recovery", "periodization"),
    "reconcile": ("recovery", "training-load"),
    "schedule": ("recovery",), "review": (), "revise": (),
}


def _samples(activities: list[dict]) -> tuple[str, ...]:
    """只看有哪些输入字段来选示例。训练性质、圈的用途和关键课由模型判断。"""
    tags = set()
    for item in activities:
        if item.get("confirmed") or item.get("kind") == "strength":
            tags.add("confirmed")
        schemes = item.get("schemes") or []
        if schemes:
            tags.add("multiple" if len(schemes) > 1 else "single")
        elif item.get("distance_m") is not None and not item.get("confirmed"):
            tags.add("summary")
    return tuple(sorted(tags))


def _sources(path: Path, purpose: str, events: list[int], snapshots: list[dict]) -> list[dict]:
    """按本次用途重新核对权限和原文版本，跨目的合并后另查整份请求容量。"""
    unique = {}
    for hit in snapshots:
        # 搜索分数和排名随查询变化，只比较资料本身的版本与内容。
        prior = unique.setdefault(hit["id"], hit)
        if any(prior.get(k) != hit.get(k) for k in ("version", "document_version", "content_hash", "excerpt",
                                                  "scope", "applicable_events", "evidence_status", "locator")):
            raise SkillError("同一资料存在不同版本，请重新检索")
    # 单次搜索限制候选数，合并多个目的后由完整请求的容量检查控制大小。
    if not unique:
        return []
    with connect(path) as db:
        db.begin()
        current = checked_knowledge(db, list(unique.values()), model_use=True, purpose=purpose)
    if len(current) != len(unique):
        raise SkillError("资料已变更或不再授权，请重新检索")
    for hit in current:
        scope = hit["scope"]
        allowed = hit["applicable_events"] if scope == "event" else EVENT_GROUPS.get(scope, ())
        if scope != "general" and not set(events).intersection(allowed):
            raise SkillError("资料与本次选定项目不符")
    return current


class PlanPrompts:
    """一份新计划使用一个实例。job 是任务编号，db_path 为项目已有的 MySQL 配置路径。"""

    def __init__(self, catalog: SkillCatalog, job: str, db_path: Path):
        """由备赛入口显式选择，复用启动时登记的目录，不经聊天意图识别。"""
        self.catalog = catalog
        self.skill = catalog.select("plan", job)
        self.db_path = db_path

    def index(self) -> str:
        """只读共用目录，供需要先选主题的步骤使用。已知主题可直接准备请求。"""
        return training_knowledge(self.skill.root, ("index",), self.skill.job, self.skill.version)[0]

    def search(self, terms: list[str], events: list[int], *, review: bool = False,
               phase: str | None = None) -> dict:
        """按后端已确认的项目查原文。复核的词来自实际课表，不沿用生成时的检索结果。"""
        if not events:
            raise SkillError("排课检索缺少比赛项目")
        return search_knowledge(self.db_path, terms, events_m=events, phase=phase,
                                purpose="review" if review else "plan", allow_background=True,
                                model_use=True, display_required=True)

    def prepare(self, stage: str, *, todo: dict, task: dict, data: dict,
                topics: tuple[str, ...] = (), hits: tuple[dict, ...] = (),
                independent: tuple[dict, ...] = ()) -> tuple[str, dict]:
        """返回供模型使用的指令和数据。hits 为当前依据，复核时另传重新检索的 independent。"""
        if stage not in _FIELDS:
            raise SkillError("未登记的排课步骤")
        events = task.get("events_m")
        if (not todo or not isinstance(events, list) or not events
                or any(type(event) is not int or event not in EVENTS for event in events)):
            raise SkillError("需要任务板和已选比赛项目")
        if stage == "outline" and len(hits) > MAX_HITS:
            raise SkillError("提纲资料超出单次检索上限")
        step = PLAN_STEPS.get(stage)
        reviewing = stage == "review" or (step is not None and step.review)
        if (independent and not reviewing) or (hits and stage in {"select", "recent", "retrieval"}):
            raise SkillError("当前步骤不接受这组原文")
        if stage in {"revise", "amend"} and (
                not isinstance(data.get("draft"), dict) or data["draft"].get("status") != "draft"):
            raise SkillError("只能修正未启用的草稿")
        payload = {"todo": todo, "task": task, "stage": stage}
        payload.update({key: data[key] for key in _FIELDS[stage] if key in data})
        if stage == "outline" and payload.get("recent_training") is not None:
            # 批次已处理完，不能把所有原始分圈重新塞入提纲请求。
            payload.pop("activities", None)
        if stage == "retrieval":
            payload["directory"] = self.index()
        elif stage not in {"recent", "select"}:
            purpose = "review" if reviewing else "plan"
            payload["sources"] = _sources(self.db_path, purpose, events, [*hits, *independent])
            if stage in {"outline", "assess", "weekly_overview", "weekly_load", "schedule", "reconcile"}:
                prefix = {"assess": "R", "outline": "K", "weekly_overview": "V", "weekly_load": "W", "schedule": "D", "reconcile": "V"}[stage]
                # 长哈希与真实编号只用于本机复查。提纲内的短编号通过本次出处清单回查。
                payload["sources"] = [
                    {"id": f"{prefix}{i}", "allowed_events_m": source_events(h, events),
                     **{k: h[k] for k in ("title", "locator", "scope", "applicable_events", "excerpt")}}
                    for i, h in enumerate(payload["sources"], 1)
                ]
                # 把项目可用编号直接列给模型，服务端仍独立核对原文范围。
                payload["citations_by_event"] = {
                    str(event): [s["id"] for s in payload["sources"] if event in s["allowed_events_m"]]
                    for event in events
                }
                payload["citations_by_event"]["general"] = [
                    s["id"] for s in payload["sources"] if s["scope"] == "general"
                ]
            if step:
                # 保留原始资料编号，生成和复核共用同一出处，不发送存储元数据。
                payload["sources"] = [
                    dict(id=h["id"], allowed_events_m=source_events(h, events), excerpt=h["excerpt"])
                    for h in payload["sources"]
                ]
            if stage in ("weekly_plan", "daily_plan"):
                # 只发送批内短编号，避免模型抄写数据库主键出错。
                for i, source in enumerate(payload["sources"], 1):
                    source["id"] = f"V{i}" if stage == "weekly_plan" else f"D{i}"
            if reviewing:
                # 同一段原文只发送一次，但要保留两种来源，便于判断是否有新增依据。
                payload["original_ids"] = list(dict.fromkeys(hit["id"] for hit in hits))
                payload["independent_ids"] = list(dict.fromkeys(hit["id"] for hit in independent))
        if stage == "weekly_load" and "phase" in payload:
            # 给原文分句编号，模型只选句子，不必重抄含 OCR 换行和数字的文字。
            for source in payload["sources"]:
                passages = re.split(r"(?<=[。；！？])|\n\s*\n", source.pop("excerpt"))
                source["passages"] = {f"{source['id']}.{i}": part.strip()
                                      for i, part in enumerate(passages, 1) if part.strip()}
            # 其他阶段的项目即使获准引用也不能用于本段，避免模型选错项目。
            payload["citations_by_event"] = {
                str(e): payload["citations_by_event"][str(e)] for e in payload["phase"]["events_m"]
            }
        examples = _samples(payload.get("activities") or []) if stage == "recent" else ()
        selected = tuple(dict.fromkeys((*_DEFAULTS[stage], *topics)))
        step_prompt = self.skill.prompt(stage, selected, examples=examples)
        instruction = self.catalog.common(self.skill.job) + "\n" + step_prompt
        if stage == "daily_plan" and "week_goal" in payload:
            # 将限定编号紧邻输出约定，避免从整个候选池跨项目引用。
            refs = {g["id"]: g["refs_by_event"] for g in payload["week_goal"].get("purposes", [])
                    if "refs_by_event" in g}
            instruction += f"\n最终逐段核对 goal_id → event_m → source_id，只可使用以下组合 {refs}。"
            instruction += "在这些原文支持的范围内选练习，原则可结合个人近期能力推导剂量，举例须单列原例。"
        if stage == "weekly_load" and "phase" in payload:
            # 把项目与原句的对应关系靠近输出约定，减少模型混用同批其他项目的引用。
            constraints = payload["citations_by_event"]
            instruction += f"\n本批 event_m 与 quote 可用前缀严格对应 {constraints}。逐项核对，不能跨项目。"
            instruction += "兼项共用的耐力或力量课按实际服务的项目引用，不要全部标成最近的比赛项目。"
            for goal in payload.get("overall_goals", []):
                if not goal["later_days"]:
                    counts = goal["remaining"]
                    instruction += (f"本段训练日期去重恰好{counts['training_days']}天，run恰好{counts['running_days']}天，"
                                    f"strength恰好{counts['strength_days']}天，hard恰好{counts['hard_days']}天且不相邻。"
                                    "先按日规划再合并为每个目的的日期列表。")
                    if counts["training_days"] == counts["running_days"]:
                        instruction += "每个训练日都有跑步，全部力量和体能日期只能选跑步日。"



        size = check_plan_request(instruction, payload)
        _LOG.info("plan job=%s stage=%s topics=%s input_size=%d", self.skill.job, stage, selected, size)
        return instruction, payload


def select_sources(prompts: PlanPrompts, queries: list[tuple[list[str], list[int]]], *, phase: str | None = None) -> list[dict]:
    """各问题取样后按片段编号去重，多个目标合计仍不超过八段。"""
    groups = []
    for terms, scope in queries:
        hits = prompts.search(terms, scope, phase=phase)["data"]["hits"]
        # 专项问题优先取该项目已登记的原文。通用原理仍保留在候选中。
        if "间歇跑" in terms and "重复跑" in terms:
            # 先看能对照两种方法及恢复条件的段落，减少只列课例的命中。
            hits.sort(key=lambda h: (not all(t in h["excerpt"] for t in ("间歇", "重复")),
                                     not h["excerpt"].strip().startswith(("重复跑", "间歇跑")),
                                     "恢复" not in h["excerpt"], h["scope"] != "general"))
        elif "间歇跑法" in terms:
            hits.sort(key=lambda h: ("间歇" not in h["excerpt"], "恢复" not in h["excerpt"],
                                     "心率" not in h["excerpt"]))
        elif len(scope) == 1 and "专项强度" in terms:
            hits.sort(key=lambda h: scope[0] not in h["applicable_events"])
        elif "赛前减量" in terms:
            # 近期比赛优先取直接讨论减量的原文，避免八段配额被泛泛的赛前描述占满。
            hits.sort(key=lambda h: "赛前减量" not in h.get("topics", []))
        groups.append(hits)
    return merge_sources(groups)


def purpose_sources(hits: list[dict], purpose: str, events: list[int]) -> list[dict]:
    """按训练目的核对候选。单独命中休息、负荷等辅助条件不能证明练习方法。"""
    subject = normalize_search_text(purpose).strip()
    core = re.sub(r"(?<=..)(?:训练|练习|方法|安排)$", "", subject)
    labels = set(query_tags(subject))
    related = RELATED.get(subject, RELATED.get(core, ()))
    # 自由命名的复合目的仍允许模型的多种检索词发挥作用，不要求逐字出现整句话。
    known = bool(labels or related or subject in {"lt1", "lt2"})
    ranked = []
    for hit in hits:
        if not source_events(hit, events):
            continue
        heading = normalize_search_text(hit.get("heading", ""))
        body = re.sub(r"\s+", "", normalize_search_text(hit.get("excerpt", "")))
        text = heading + "\n" + body
        direct = subject in text or core in text
        tagged = bool(labels.intersection(hit.get("topics", [])))
        links = sum(term in text for term in related)
        if known and not (direct or tagged or links):
            continue
        # 轻松跑在热身清单中出现，不足以说明它适合作为独立恢复课。
        if core in {"恢复跑", "轻松跑"} and "准备活动" in body and "恢复" not in text:
            continue
        # 能解释训练方法的原文优先；贡献度、选材与战术仅作背景。
        background = bool(re.search("贡献度|选材|比赛战术", heading))
        if background and "贡献度" in heading and not re.search("训练方法|组间|每组", body):
            continue
        method = bool(re.search(r"间歇时间|练习时间|训练方式|每组|组间|放松恢复|\d+(?:分钟|组|趟|[×*])", body))
        score = (not background, method, direct, subject in heading, links, tagged)
        ranked.append((score, hit))
    return [hit for _, hit in sorted(ranked, key=lambda pair: pair[0], reverse=True)]


def merge_sources(groups: list[list[dict]], limit=MAX_HITS) -> list[dict]:
    """各组轮流取候选，重复片段只占一个位置，排课可以为多个目的分别保留候选。"""
    selected = {}
    for index in range(max(map(len, groups), default=0)):
        for hits in groups:
            if index < len(hits):
                hit = hits[index]
                selected.setdefault(hit["id"], hit)
                if len(selected) == limit:
                    return list(selected.values())
    return list(selected.values())


def purpose_matches(search, hits, purpose, events, terms=(), kind=None):
    """主目的始终单查，合并扩展词结果后再过滤。仍无匹配才分别补查方法名。"""
    candidates = {h["id"]: h for h in [*search([purpose], events), *hits]}
    # 自由命名如“伤防控与跑姿稳定”可能没有标签。此时用已确认的训练类别兜底，
    # 不让只有赛前或休息关键词的片段自动成为力量课依据。
    core = re.sub(r"^\s*\d+\s*米\s*", "", purpose) or purpose
    category = {"strength": "力量训练", "technique": "跑步技术", "conditioning": "体能训练"}.get(kind)
    if category and not (query_tags(core) or core in RELATED):
        candidates.update({h["id"]: h for h in search([category], events)})
        core = category
    matches = purpose_sources(list(candidates.values()), core, events)
    if matches:
        return matches
    # 课程名称有时带项目，去除项目前缀后仍须核对资料的适用项目。
    for term in dict.fromkeys([core, *terms, *RELATED.get(core, ())]):
        if term and term not in (purpose, category):
            candidates.update({h["id"]: h for h in search([term], events)})
    return purpose_sources(list(candidates.values()), core, events)
