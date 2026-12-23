"""安排训练问答，先搜本机资料，再核对并发布允许展示的结果。"""

import logging
import re
from collections import Counter
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pymysql

from racecoach.adapters.chat_model import ChatModel, ChatModelError, InvalidModelOutput, configured_chat_model
from racecoach.application import chat_history, chat_summary
from racecoach.application.chat_context import MAX_CALLS, ContextChanged, ContextLimit, complete_step
from racecoach.application.chat_policy import permission
from racecoach.domain.knowledge import EVENTS, MAX_QUERIES, PROJECT_WORD, distance_roles, normalize_search_text, target_events
from racecoach.domain.session_analysis import MISSING_LAST_BOUT
from racecoach.application.agent_tools import AgentTools, ToolDenied
from racecoach.application.skills import Skill, SkillCatalog, SkillError
from racecoach.storage.chat_jobs import ChatExpired, ChatJobs, ChatLease, WORKFLOW_VERSION, consent_for
from racecoach.storage.chat_safety import safety, set_safety
from racecoach.storage.database import Connection, connect
from racecoach.storage.knowledge_search import MAX_QUERY_LENGTH
from racecoach.storage.session_analysis import MAX_CHOICES
from racecoach.storage.sync_jobs import digest, now_utc, stamp

_LOG = logging.getLogger(__name__)
# 后端统一维护工作顺序。一个界面阶段可以包含多个动作，例如复核通过后才发布。
_PHASES = {
    "routing": ("理解问题", ()),
    "selecting": ("等待选课", ("select",)),
    "retrieving": ("查找资料", ("compute", "retrieve")),
    "answering": ("整理回答", ("answer",)),
    "verifying": ("核对出处", ("verify", "publish")),
}


def _set_steps(todo: dict, route: str) -> list[str]:
    """根据后端执行顺序生成进度与必要动作。只有单课分析需要选课和计算个人指标。"""
    steps, required = {}, []
    for stage, (label, actions) in _PHASES.items():
        if route != "diagnosis" and stage == "selecting":
            continue
        steps[stage] = label
        required.extend(action for action in actions if route == "diagnosis" or action != "compute")
    todo.update(steps=steps, required_steps=required)
    return required


def _pending_steps(todo: dict, stage: str) -> list[str]:
    """进入下一步前核对实际执行顺序，防止漏掉选课、计算或复核。"""
    pending = [step for step in todo["steps"] if step not in todo["completed_steps"]]
    if not pending or pending[0] != stage:
        raise SkillError("当前步骤与任务进度不一致")
    return pending


Publisher = Callable[[Connection], dict]
Advance = Callable[[str], float]


def _report(summary: str, *, outcome: str = "knowledge_gap", missing: tuple[str, ...] = (),
            hits: list[dict] | None = None, model_name: str | None = None) -> dict:
    """整理结案报告。数据库只保留出处编号及核对用字段，查看时从知识库重读原文。"""
    sources = hits or []
    result = {"final_report": {"goal": "训练知识问答", "outcome": outcome, "summary": summary,
                               "evidence_ids": [hit["id"] for hit in sources], "missing": list(missing),
                               "next_action": None},
              "_evidence": [{key: hit[key] for key in ("id", "content_hash", "document_version",
                                                       "evidence_status", "locator", "applicable_events", "scope", "heading")}
                            for hit in sources]}
    if model_name:
        result["model_notice"] = f"该结果为【{model_name}】大模型给出的建议，仅供参考。"
    return result


def _local_terms(question: str) -> tuple[list[str], list[int]]:
    """本机独立运行时直接抽取原话中的短语，不依赖另建同义词表。"""
    text = normalize_search_text(question)
    events = target_events(text)
    subject = PROJECT_WORD.sub("", text)
    phrases = re.split(r"[，。！？；、,.!?;\n]+|是什么意思|什么是|是什么|有什么|怎么|如何", subject)
    cleaned = [re.sub(r"^(?:请问|请解释|请介绍|我想了解|关于|给我一份|可以直接用|的)+|(?:[吗呢]|的)+$", "", item.strip()).strip()
               for item in phrases]
    return list(dict.fromkeys(item[:MAX_QUERY_LENGTH] for item in cleaned if item))[:MAX_QUERIES], events


def _model_todo(todo: dict) -> dict:
    """只复制本次模型需要的业务字段，保留步骤进度，隐藏任务编号和本地内部标识。"""
    keys = ("goal", "resolved_question", "current_step", "completed_steps", "open_items", "today", "safety_answer", "required_steps", "suggested_goal", "suggested_steps",
            "events_m", "phase", "repetitions_m", "pace_m", "background_only", "missing_events_m")
    return {key: todo[key] for key in keys if key in todo}


def _plan(todo: dict, data: dict, skill: Skill) -> None:
    """保留用户原话。模型可概括目标，不能改变步骤顺序、删除复核或授权新工具。"""
    required = _set_steps(todo, skill.route)
    plan = data.get("todo_plan")
    if plan is None:
        return  # 旧模型缺少计划时按已校验的固定流程执行。
    if not isinstance(plan, dict) or not isinstance(plan.get("steps"), list) or len(plan["steps"]) > 12:
        raise ChatModelError("任务步骤格式错误。")
    goal = plan.get("goal")
    if not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 1000:
        raise ChatModelError("任务目标格式错误。")
    todo["suggested_goal"] = goal.strip()
    # 兼容上一版对象格式，忽略未知步骤，必须执行的步骤由后端补齐。
    proposed = [step.get("step") if isinstance(step, dict) else step for step in plan["steps"]]
    if any(not isinstance(step, str) for step in proposed):
        raise ChatModelError("任务步骤必须有名称。")
    todo["suggested_steps"] = [step for step in required if step in proposed]


def _route(response: dict, original_events: list[int]) -> tuple[str, list[str], list[int], str | None]:
    """核对分流格式并保留用户明确指定的项目。模型无权扩大获准的数据范围。"""
    data = response.get("data")
    if _needs_safety_review(response) and not isinstance(data, dict):
        return "safety", [], original_events, None
    if response.get("schema_version") != 1 or not isinstance(data, dict):
        raise ChatModelError("问答分流格式错误。")
    safety = data.get("safety")
    if safety in ("pause", "clarify"):
        return "pause" if safety == "pause" else "safety_question", [], original_events, None
    if _needs_safety_review(response):
        return "safety", [], original_events, None
    if safety != "normal":
        raise ChatModelError("问答分流缺少安全判断。")
    missing = data.get("missing_fields", [])
    if not isinstance(missing, list) or any(not isinstance(field, str) for field in missing):
        raise ChatModelError("缺项字段格式错误。")
    if missing or response.get("status") == "needs_input" or data.get("route") == "clarify":
        return "clarify", [], original_events, None
    if response.get("status") != "ok":
        raise ChatModelError("问答分流状态无效。")
    route = data.get("route")
    if route == "small_talk":
        route = "smalltalk"
    if route in ("activity_query", "plan", "revision", "smalltalk"):
        return route, [], original_events, None
    query = data.get("knowledge_query")
    if route == "diagnosis" and not isinstance(data.get("activity_query"), dict) and not data.get("session_ref"):
        return "clarify", [], original_events, None
    if route not in ("knowledge", "diagnosis") or not isinstance(query, dict):
        raise ChatModelError("问答分流缺少搜索条件。")
    words, events, phase = query.get("queries"), query.get("events_m"), query.get("phase")
    if (not isinstance(words, list) or not 1 <= len(words) <= MAX_QUERIES
            or any(not isinstance(word, str) or not 1 <= len(word.strip()) <= MAX_QUERY_LENGTH
                   or "\x00" in word for word in words)
            or (phase is not None and (not isinstance(phase, str) or len(phase) > 32 or "\x00" in phase))
            or not isinstance(events, list) or len(events) > len(EVENTS)
            or any(type(event) is not int or event not in EVENTS for event in events)):
        raise ChatModelError("本机搜索条件不合规。")
    return route, words, original_events or list(dict.fromkeys(events)), phase


_FACT = re.compile(r"\{fact:(F[1-9][0-9]*)\}")
_NUMBER = re.compile(r"\d|[零〇一二三四五六七八九十百千万两半]+\s*(?:组|次|趟|圈|公里|米|秒|分|小时|公斤|千克|成|点|%)|百分之")


def _draft_claims(response: dict, evidence: dict[str, dict], facts: dict[str, str]) -> tuple[list[dict], bool]:
    """只把格式正确且引用本次资料的结论交给独立复核。"""
    data = response.get("data")
    if "status" in response and response["status"] not in ("ok", "knowledge_gap"):
        raise ChatModelError("模型未确认回答成功。")
    if (response.get("schema_version") != 1 or "status" not in response
            or not isinstance(data, dict) or not isinstance(data.get("claims"), list)):
        raise InvalidModelOutput("回答格式错误。", "invalid_claims")
    # 先数完整批次，后出现的冲突也必须让先出现的同编号结论失效。
    counts = Counter(item["claim_key"].strip() for item in data["claims"]
                     if isinstance(item, dict) and isinstance(item.get("claim_key"), str))
    claims = []
    for item in data["claims"]:
        if not isinstance(item, dict):
            continue
        key, text, ids = item.get("claim_key"), item.get("text"), item.get("evidence_ids")
        # 普通知识问答没有个人事实。单课分析仍要求提供真实、非空的事实编号。
        fact_ids = item.get("fact_ids", [])
        # 普通问答不接受个人事实。单课的每项解释必须同时引用真实的本课事实和资料。
        if (not isinstance(fact_ids, list) or bool(facts) != bool(fact_ids) or len(fact_ids) > 12
                or any(not isinstance(ref, str) or ref not in facts for ref in fact_ids)):
            continue
        if (isinstance(key, str) and 1 <= len(key) <= 64 and key == key.strip() and counts[key] == 1
                and isinstance(text, str) and 1 <= len(text.strip()) <= 500
                and isinstance(ids, list) and 1 <= len(ids) <= 8
                and all(isinstance(ref, str) and ref in evidence for ref in ids)):
            if facts:
                # 核对占位符和引用同时通过后，再用本课原值展开。复核与网页看到同一句话。
                refs = _FACT.findall(text)
                free = normalize_search_text(_FACT.sub("", text))
                if (not set(refs).issubset(fact_ids) or "{" in free or "}" in free
                        or _NUMBER.search(free)):
                    continue
                text = _FACT.sub(lambda match: facts[match[1]], text)
                if len(text) > 500:
                    continue
            claims.append({"claim_key": key, "text": text.strip(), "fact_ids": fact_ids, "evidence_ids": list(dict.fromkeys(ids))})
    # 复核最多接收八条。先在整批排除重复编号，再取有效结论，避免第九条导致整份回答作废。
    accepted = claims[:8]
    incomplete = response["status"] == "knowledge_gap" or len(accepted) != len(data["claims"])
    return accepted, incomplete


def _supported(response: dict, claims: list[dict]) -> list[dict]:
    """只保留被复核明确支持且恰好评过一次的结论，缺失或冲突的评审结果不能发布。"""
    # 兼容旧版顶层 reviews。若模型仅给它套了 data 外层，须逐条完整复核，
    # 且没有状态冲突、其他指令或错误信息，才能按旧版处理。绝不补造单条判断。
    if ("status" not in response and set(response) <= {"data", "schema_version"}
            and response.get("schema_version", 1) == 1 and isinstance(response.get("data"), dict)
            and set(response["data"]) == {"reviews"}):
        items = response["data"]["reviews"]
        if (not isinstance(items, list) or len(items) != len(claims)
                or any(not isinstance(item, dict) or not isinstance(item.get("claim_key"), str)
                       or item.get("status") not in ("supported", "partial", "unsupported", "unavailable")
                       for item in items)
                or {item["claim_key"] for item in items} != {claim["claim_key"] for claim in claims}):
            raise ChatModelError("出处复核缺少完整的逐条判断。")
        response = response["data"]
    if "data" in response:
        if ("reviews" in response or response.get("schema_version") != 1 or response.get("status") != "ok"
                or not isinstance(response["data"], dict)):
            raise ChatModelError("出处复核状态错误。")
        response = response["data"]
    elif response.get("status", "ok") != "ok":
        raise ChatModelError("出处复核未成功。")
    reviews = response.get("reviews")
    if not isinstance(reviews, list):
        raise InvalidModelOutput("出处复核格式错误。", "invalid_reviews")
    reviewed: dict[str, list] = {}
    for review in reviews:
        if isinstance(review, dict) and isinstance(review.get("claim_key"), str):
            reviewed.setdefault(review["claim_key"].strip(), []).append(review.get("status"))
    return [claim for claim in claims if reviewed.get(claim["claim_key"]) == ["supported"]]


def _needs_safety_review(response: dict) -> bool:
    """识别模型请求停止发布的两种结果，界面仅显示系统提示。"""
    return response.get("status") == "needs_safety_review" or response.get("needs_safety_review") is True


def _paused(db: Connection) -> bool:
    """读取本机档案当前的安全状态。"""
    return safety(db)["safety_state"] == "paused"


def _paused_report() -> dict:
    """训练建议暂停时显示固定提示。"""
    return _report("当前已暂停训练建议。", outcome="paused")


def _safety_report(db: Connection) -> dict:
    """返回固定的问答安全提示，优先展示档案已经暂停的状态。"""
    if _paused(db):
        return _paused_report()
    return _report("这条问题涉及身体状况，已停止本次训练建议。", outcome="safety")


def _pending(question: str, model: ChatModel, purpose: str) -> dict:
    """只保存问题摘要和此次确认范围。十五分钟内仅能接续一次。"""
    return {"question_hash": digest(question), "expires": stamp(now_utc() + timedelta(minutes=15)),
            **permission(model, purpose, question)}


def _clarify(question: str, model: ChatModel) -> dict:
    """一次性澄清当前、过去或引用，等待期间不写入持续暂停。"""
    result = _report("你提到的是自己现在的情况、以前的经历，还是在转述别人的话？", outcome="needs_input")
    result["_clarification"] = _pending(question, model, "clarification")
    return result


def _offer(tools: AgentTools, db: Connection, filters: dict, question: str, search: dict, model: ChatModel,
           expected: dict | None = None) -> dict:
    """本机保存原问题的校验值、检索条件与任务目标。候选记录不会发给模型。"""
    if _paused(db):
        return _paused_report()
    offered = tools.read("query_activities", db, filters=filters)
    summary, choices = offered["summary"], offered["choices"]
    if expected:
        # 临时编号只缩小原候选范围。版本、归属或时段已变化时，不自动选中另一条。
        choices = [item for item in choices if item["snapshot"] == expected]
        if not choices:
            return _changed(db)
        summary = "请确认是否继续分析这堂训练。"
    result = _report(summary, outcome="needs_input")
    if choices:
        result["_selection"] = {**_pending(question, model, "analysis"), "choices": choices, "search": search}
    return result


def _changed(db: Connection) -> dict:
    """版本、归属或选择已改变，用户须重新指定训练。"""
    return _paused_report() if _paused(db) else _report("训练或选择已失效，请重新提问。", outcome="stale")


def _with_session(tools: AgentTools, db: Connection, snapshot: dict, result: dict, facts: dict) -> dict:
    """在发布事务内核对本课并附上代码直接生成的事实。模型失败时也能看事实。"""
    if _paused(db):
        return _paused_report()
    if not tools.read("query_activities", db)["valid"]:
        return _changed(db)
    result["_session"] = snapshot
    report = result["final_report"]
    report["goal"] = "单堂训练分析"
    result["observations"] = {"day": snapshot["local_date"], "items": list(facts.values())}
    return result


class PermissionChanged(RuntimeError):
    """用户看到的接收方或安全状态已变化，本次不得再发送。"""


class CoachChat:
    """组织独立的问答任务，按真实步骤推进，只交付已经核对的正文和引用。"""

    def __init__(self, db_path: Path):
        """绑定问答和知识检索共用的本机数据库。"""
        self.db_path = db_path
        self.jobs = ChatJobs(db_path)
        self.skills = SkillCatalog()

    @staticmethod
    def policy(purpose: str, question: str = "") -> dict:
        """读取模型显示信息。无效配置不影响本机暂停和状态查询。"""
        try:
            return permission(configured_chat_model(), purpose, question)
        except ChatModelError:
            return {"recipient": "模型配置无效", "fields": "", "policy": None}

    def settings(self) -> dict:
        """返回首次提问的确认范围。页面不需要知道模型密钥。"""
        with connect(self.db_path) as db:
            current = safety(db)
        info = self.policy("question")
        token = consent_for(info.pop("policy"), current["epoch"])
        return {**current, **info, "consent": token}

    def run(self, job_id: str) -> None:
        """后台领取任务。模型草稿只在本次执行的临时进度中保存。"""
        with self.jobs.worker(job_id) as lease:
            if lease:
                self._execute(lease)

    def _execute(self, lease: ChatLease) -> None:
        """恢复时重新读取并校验本机事实。成功保存过的模型步骤按输入指纹复用。"""
        job_id = lease.job_id
        question = lease.inputs["text"]
        if lease.inputs.get("version") != WORKFLOW_VERSION:
            self.jobs.finish(lease, "failed", lambda db: _report("问答流程已更新，请重新提问。", outcome="stale"))
            return
        todo = {"task_id": lease.inputs["task_id"], "goal": question,
                "completed_steps": list(lease.inputs.get("completed", []))}
        # 首次请求只做分类，选中流程后才知道是否需要选课和计算个人指标。
        todo["steps"] = {"routing": _PHASES["routing"][0]}
        current_stage = None

        inputs = lease.inputs
        answer = inputs.get("safety_answer")
        if answer:
            todo["safety_answer"] = answer
        purpose = "analysis" if "snapshot" in inputs else "clarification" if answer else "question"

        def authorized() -> bool:
            """每次复查同一接收方。纯本机路径不读取密钥。"""
            return inputs.get("local_only") or self.policy(purpose, question)["policy"] == inputs.get("policy")

        tools = AgentTools(self.db_path, lease, authorized)
        # 接续选课时沿用首次识别的接收方。仅本机检索不保存可外发的历史授权。
        if not inputs.get("local_only"):
            lease.checkpoint["history_policy"] = self.policy("question")["policy"]
        prior_hash = inputs.get("search", {}).get("history_hash")
        if prior_hash:
            todo["history_hash"] = prior_hash

        def check_history(db: Connection) -> None:
            """模型执行期间或等待选课时，若先前引用或活动失效，停止使用旧改写。"""
            if todo.get("history_hash"):
                context = chat_history.read_history(db, inputs["task_id"], lease.checkpoint["history_policy"],
                                                    inputs["timezone"])
                if context.fingerprint() != todo["history_hash"]:
                    raise ContextChanged()

        def pause(db: Connection) -> dict:
            """与问答结案共用一次写事务，暂停操作只记录任务编号。"""
            set_safety(db, "paused", inputs["epoch"], job_id, job_id, automatic=True)
            return _paused_report()

        def enter(stage: str) -> float:
            """保存任务板和已完成步骤，返回下一步还能使用的秒数。"""
            nonlocal current_stage
            if current_stage is not None:
                # 保持已发送的任务板不变，避免下一步修改前一次请求的记录。
                todo["completed_steps"] = [*todo["completed_steps"], current_stage]
            current_stage = stage
            todo["current_step"] = stage
            if stage == "routing":
                todo["today"] = inputs["today"]
            todo["open_items"] = _pending_steps(todo, stage)
            if stage == "answering":
                prior = lease.checkpoint.setdefault("sources", todo["sources"])
                if prior != todo["sources"]:
                    raise ContextChanged()
            lease.checkpoint["next_step"] = stage
            seconds = self.jobs.advance(lease, stage, todo)
            with connect(self.db_path) as db:
                current = safety(db)
                check_history(db)
            if current["safety_state"] != "clear" or current["epoch"] != inputs.get("epoch"):
                raise PermissionChanged()
            if not authorized():
                raise PermissionChanged()
            return seconds

        try:
            if answer == "current":
                publish = pause
            elif answer == "uncertain":
                publish = _safety_report
            elif "snapshot" in lease.inputs:
                publish = self._analyze(tools, lease.inputs, todo, enter)
            else:
                publish = self._prepare(tools, inputs, todo, enter, pause)

            def checked_publish(db: Connection) -> dict:
                """在结案事务内复查历史，避免迟到回答绕过资料撤回。"""
                # 暂停只依赖本轮安全判断。历史失效可以阻止回答，但不能阻止用户暂停。
                if publish is not pause:
                    check_history(db)
                return publish(db)

            self.jobs.finish(lease, "succeeded", checked_publish)
        except SkillError as error:
            _LOG.warning("skill unavailable job=%s reason=%s", job_id, error)
            self.jobs.finish(lease, "failed", lambda db: _report(
                "问答流程文件缺失或版本不兼容，请检查内置 Skill 后重启服务。", outcome="failed"))
        except ToolDenied as error:
            code = str(error)
            stale = code in ("forbidden", "stale_snapshot")
            message = "任务授权或数据已改变，请重新提问。" if stale else "读取资料失败，请核对问题后重试。"
            self.jobs.finish(lease, "succeeded" if stale else "failed",
                             lambda db: _report(message, outcome="stale" if stale else "failed"))
        except ContextLimit as error:
            self.jobs.finish(lease, "failed", lambda db: _report(error.help_text, outcome="context_limit"))
        except (PermissionChanged, ContextChanged):
            self.jobs.finish(lease, "succeeded", lambda db: _report("授权、资料或模型配置已改变，请重新提问。", outcome="stale"))
        except ChatExpired:
            return  # 状态查询会结案，逾期的处理者不能覆盖任务。
        except (ChatModelError, OSError, pymysql.Error, ValueError) as error:
            _LOG.warning("训练问答失败 job=%s error=%s", job_id, type(error).__name__)
            stage = _PHASES.get(current_stage, ("处理问答", ()))[0]
            message = ((error.help_text or f"模型在“{stage}”时未返回可用结果，请重试。")
                       if isinstance(error, ChatModelError) else "本机问答处理失败，请重试。")
            self.jobs.finish(lease, "failed", lambda db: _report(message, outcome="failed"))

    def _prepare(self, tools: AgentTools, inputs: dict, todo: dict, enter: Advance, pause: Publisher) -> Publisher:
        """按问答范围寻找证据，返回在发布事务内执行的最后一步。"""
        with connect(self.db_path) as db:
            if _paused(db):
                return lambda db: _paused_report()
            today = tools.read("get_profile", db)["today"]
        question = inputs["text"]
        model = None if inputs.get("local_only") else configured_chat_model()
        purpose = "clarification" if inputs.get("safety_answer") else "question"
        if permission(model, purpose, question)["policy"] != inputs.get("policy"):
            raise PermissionChanged()
        queries, events = _local_terms(question)
        phase = None
        seconds = enter("routing")
        if not model:
            _set_steps(todo, "knowledge")
        if model:
            todo["today"] = today
            # 只给识别步骤获准的未摘要历史和旧摘要。下游步骤只拿原问题、已校验的补全问题及本次依据。
            context = chat_history.History(None)
            progress = tools.lease.checkpoint
            if not self.skills.legacy and progress.get("history_policy"):
                with connect(self.db_path) as db:
                    db.begin()
                    context = chat_history.read_history(db, inputs["task_id"], progress["history_policy"],
                                                        inputs["timezone"], prepare=True)
            payload = {"todo": _model_todo(todo), "user_input": question, "skills": list(self.skills.entries.values())}
            instruction = self.skills.routing_prompt(tools.lease.job_id, follow_up=bool(context.recent or context.summary))
            context = chat_summary.prepare(self.jobs, tools, self.skills, model, todo, payload, instruction, context, seconds)
            history, refs = context.routing_turns(), context.refs
            if history or context.summary:
                todo["history_hash"] = context.fingerprint()
                if history:
                    payload["history"] = history
                if context.summary:
                    payload["summary"] = context.summary
            response = complete_step(self.jobs, tools, model, "routing", todo, instruction, payload, seconds)
            count = progress["history_count"]
            history = history[-count:] if count else []
            summary = context.summary if progress["used_summary"] else {}
            route, queries, events, phase = _route(response, events)
            if route == "pause":
                return pause
            if route == "safety_question":
                if inputs.get("safety_answer"):
                    return _safety_report
                return lambda db: _clarify(question, model)
            if route == "safety":
                return _safety_report
            if route in ("knowledge", "diagnosis"):
                resolved = chat_history.resolve(question, response["data"], history, queries, events, phase, summary)
                if not resolved:
                    return lambda db: _report("请说明你指的训练主题或具体哪堂课。", outcome="clarify")
                effective, queries, events, phase = resolved
                if not queries:
                    queries, _ = _local_terms(effective)
                scope = chat_history.positive_scope(effective)
                roles = distance_roles(scope)
                if any(roles.values()) or scope != effective:
                    events = target_events(scope)
                    todo.update(repetitions_m=roles["repetitions_m"], pace_m=roles["pace_m"])
                skill = self.skills.select(route, tools.lease.job_id)
                _plan(todo, response["data"], skill)
                if history or summary:
                    todo.pop("suggested_goal", None)
                    todo["resolved_question"] = effective
                todo["skill_version"] = skill.version
            if route == "diagnosis":
                filters = response["data"].get("activity_query")
                if not isinstance(filters, dict):
                    filters = {"day": None, "period": None, "kind": None}
                ref = response["data"].get("session_ref")
                expected = None
                if ref is not None:
                    if not isinstance(ref, str) or not any(item.get("session_ref") == ref for item in history):
                        return lambda db: _report("请指定要分析的训练日期和类型。", outcome="clarify")
                    expected = refs[ref]
                    if filters.get("day") not in (None, expected["local_date"]):
                        return lambda db: _report("日期与上一堂课不一致，请说明要分析哪一天。", outcome="clarify")
                    filters = {"kind": None, "period": None, **filters, "day": expected["local_date"]}
                search = {"queries": queries, "events_m": events, "phase": phase,
                          "resolved_question": todo.get("resolved_question"), "history_hash": todo.get("history_hash"),
                          "skill_version": skill.version, "goal": todo.get("suggested_goal")}
                todo.update(events_m=events, phase=phase)
                enter("selecting")
                return lambda db: _offer(tools, db, filters, question, search, model, expected)
            if route == "smalltalk":
                # 识别时同步生成社交回应，不另发历史，不允许借闲聊发布未经核对的训练建议。
                reply = response["data"].get("reply")
                if (not isinstance(reply, str) or not 1 <= len(reply.strip()) <= 120
                        or re.search(r"[\x00-\x1f<>]|https?[:：]|建议你|应该|用药|处方|配速|[0-9]+(?:米|组|次|分钟|公里|%)", reply)):
                    raise ChatModelError("闲聊回复缺失或不符合要求。")
                return lambda db: _report(reply.strip(), outcome="smalltalk")
            if route != "knowledge":
                message = {"clarify": chat_history.clarification(response["data"], history),
                           "activity_query": "请打开「训练记录」按日期查看活动。也可以告诉我想分析哪一天的训练。",
                           "plan": "暂时不能生成个人训练计划，可以查询已有训练课例。",
                           "revision": "暂时不能修改个人训练计划，可以分析已完成的一堂课。"}[route]
                return lambda db: _report(message, outcome=route)

        # 检索、写回答和复核使用同一份项目和阶段，避免改写搜法后丢失限定条件。
        todo.update(events_m=events, phase=phase)
        enter("retrieving")
        if queries:
            with connect(self.db_path) as db:
                found = tools.read("search_knowledge", db, queries=queries, events_m=events, phase=phase)
            if model and found["hits"] and found["model_use"]:
                # 兼容旧分流结果。询问现成课例时才补充课例规则和缺参数示例。
                kind = response["data"].get("answer_kind")
                example = kind == "example" or (kind != "concept" and re.search(
                    r"课例|课表|训练组合|训练示例|举例|例子", effective))
                topics = ("example",) if example else ("concept",)
                try:
                    return self._answer(tools, model, question, todo, enter, skill, topics, {}, {})
                except InvalidModelOutput:
                    # 两次输出都不可用时仍提供本地查阅入口。结案前重新检查可见性，不发布模型草稿。
                    stage = _PHASES[todo["current_step"]][0]

                    def sources_only(db: Connection) -> dict:
                        """只展示此刻仍允许查看的资料，避免把格式故障误报为知识库缺失。"""
                        hits = tools.read("check_citations", db)["hits"]
                        if not hits:
                            return _report("资料已更新或撤回，请重新提问。")
                        return _report(f"模型在“{stage}”时返回的格式不完整，暂时只展示相关原文。",
                                       outcome="sources", hits=hits)

                    return sources_only

        # 仅返回原文时没有生成步骤，仍要核对原文是否允许展示。
        todo["steps"].pop("answering")
        enter("verifying")
        return lambda db: self._publish_local(tools, db, model.name if model else None, events, inputs.get("local_only", False))

    @staticmethod
    def _publish_local(tools: AgentTools, db: Connection, model_name: str | None, events: list[int], local_only: bool = False) -> dict:
        """区分未找到资料、资料仅能本机看和没有配置模型。"""
        if _paused(db):
            return _paused_report()
        checked = tools.read("check_citations", db)["hits"]
        if not checked:
            scope = "明确适用于" + "、".join(f"{event} 米" for event in events) + "的" if events else ""
            return _report(f"本机知识库没有找到{scope}相关可展示资料。")
        if local_only:
            return _report("仅在本机检索，展开出处可查看原文。", outcome="sources", hits=checked)
        reason = ("目前只找到本机可看的资料，未找到允许发给模型的相关原文。" if model_name
                  else "尚未启用模型，当前只搜索本机原文。可在 项目根目录下的 .env 中填写 DeepSeek API Key。")
        return _report("展开下方出处可查看原文。", outcome="sources", missing=(reason,), hits=checked)

    def _analyze(self, tools: AgentTools, inputs: dict, todo: dict, enter: Advance) -> Publisher:
        """用户选择后再读本课。重新核对模型和资料，只给模型本次需要的事实。"""
        snapshot = inputs["snapshot"]
        search = inputs["search"]
        skill = self.skills.select("diagnosis", tools.lease.job_id)
        if search.get("skill_version") != skill.version:
            return _changed
        if search.get("resolved_question"):
            todo["resolved_question"] = search["resolved_question"]
        if search.get("goal"):
            todo["suggested_goal"] = search["goal"]
        todo["skill_version"] = skill.version
        _set_steps(todo, skill.route)
        todo.update(events_m=search["events_m"], phase=search["phase"])
        enter("retrieving")
        model = configured_chat_model()
        if not model or permission(model, "analysis", inputs["text"])["policy"] != inputs.get("policy"):
            return lambda db: _report("模型配置已变化，请重新提问并选课。")
        with connect(self.db_path) as db:
            db.begin()
            if _paused(db):
                return lambda db: _paused_report()
            metrics = tools.read("compute_metrics", db)
        facts = metrics["facts"]
        if metrics["needs_review"]:
            return lambda db: _with_session(tools, db, snapshot, _report(
                "原活动已更新，请先核对归课或补录详情。", outcome="facts"), facts)

        roles = distance_roles(chat_history.positive_scope(todo.get("resolved_question", inputs["text"])))
        todo.update(repetitions_m=roles["repetitions_m"], pace_m=roles["pace_m"])
        # 看到用户确认的本课之后再选检索词，无需增加一次模型调用。
        if MISSING_LAST_BOUT in facts.values():
            return lambda db: _with_session(tools, db, snapshot, _report(
                "没有单独确认的末趟数据，无法用末圈或全组平均值替代。", outcome="facts"), facts)
        with connect(self.db_path) as db:
            hits = tools.read("search_knowledge", db, **tools.search)["hits"]
        reason = None
        if not hits:
            reason = "没有找到可供本次分析的依据，只展示已记录的数据。"
        else:
            try:
                publish = self._answer(tools, model, inputs["text"], todo, enter, skill,
                                       tuple(metrics["topics"]), facts, metrics["fact_details"], snapshot)
            except ContextLimit:
                raise
            except (ChatModelError, SkillError) as error:
                _LOG.warning("单课分析未完成 error=%s", type(error).__name__)
                reason = ("分析流程文件不可用，请检查内置 Skill。只展示已记录的数据。" if isinstance(error, SkillError)
                          else (error.help_text or ("出处复核未完成。" if todo["current_step"] == "verifying"
                                                   else "未能生成单课分析。")) + "只展示已记录的数据。")
        if reason:
            return lambda db: _with_session(tools, db, snapshot, _report(reason, outcome="facts"), facts)

        def publish_analysis(db: Connection) -> dict:
            """安全暂停优先，遇到风险时只保留安全提示。"""
            result = publish(db)
            if result["final_report"]["outcome"] in {"safety", "paused", "stale"}:
                return result
            return _with_session(tools, db, snapshot, result, facts)

        return publish_analysis

    def _checked_reply(self, tools: AgentTools, model: ChatModel, todo: dict, instruction: str,
                       data: dict, seconds: float, validate: Callable):
        """问答和单课分析共用。仅在输出格式错误时重试当前步骤一次，返回校验结果或安全拦截标记。"""
        # 复核请求才包含已筛选的 claims，生成请求只包含原文和可选的本课事实。
        stage = "verifying" if "claims" in data else "answering"
        progress = tools.lease.checkpoint
        failures = progress.setdefault("output_errors", {})
        while True:
            # 恢复任务时仍使用上次的修正指令，避免将错误回复当成可复用结果。
            retry = stage in failures
            prompt = instruction
            if retry:
                prompt += "\n上次输出格式有误。按示例只返回紧凑的合法 JSON，正文使用中文引号。"
                prompt += ("保留最直接的 1 至 3 条有依据的结论，无依据则返回空数组。"
                           if stage == "answering" else "逐条核对全部 claim_key，只返回 reviews 判断。")
            try:
                reply = complete_step(self.jobs, tools, model, stage, todo, prompt, data, seconds)
                if _needs_safety_review(reply):
                    return None
                return validate(reply)
            except InvalidModelOutput as error:
                failures.setdefault(stage, []).append(error.code)
                _LOG.warning("chat_output job=%s stage=%s reason=%s", tools.lease.job_id, stage, error.code)
                # 首次生成出错仍须预留一次复核。调用次数、总截止时间和用户授权均沿用原任务。
                reserve = 1 if stage == "answering" else 0
                if retry or progress["calls"] >= MAX_CALLS - reserve:
                    raise
                with connect(self.db_path) as db:
                    db.begin()
                    if "facts" in data and not tools.read("query_activities", db)["valid"]:
                        raise ContextChanged()
                    allowed = {hit["id"] for hit in tools.read("check_citations", db)["hits"]}
                    if any(item["evidence_id"] not in allowed for item in data["evidence"]):
                        raise ContextChanged()
                # 只失效当前步骤。调用次数不回退，已完成的意图识别、检索和草稿均保留。
                progress["replies"].pop(stage, None)
                progress["requests"].pop(stage, None)
                seconds = self.jobs.advance(tools.lease, stage, todo)

    def _answer(self, tools: AgentTools, model: ChatModel, question: str, todo: dict, enter: Advance,
                skill: Skill, topics: tuple[str, ...], facts: dict[str, str], details: dict,
                snapshot: dict | None = None) -> Publisher:
        """生成待审结论，再用独立请求核对所引片段。复核输出不进入对话。"""
        # 只固定依据的版本和编号。恢复时必须重读原文、重新核对权限。
        todo["sources"] = [[hit["id"], hit["document_version"], hit["content_hash"]] for hit in tools.evidence]
        seconds = enter("answering")
        with connect(self.db_path) as db:
            if snapshot and not tools.read("query_activities", db)["valid"]:
                return _changed
            hits = tools.read("check_citations", db)["hits"]
            if not hits:
                return lambda db: _report("资料已更新或撤回，请重新提问。")
        common = self.skills.common(tools.lease.job_id)
        if "resolved_question" in todo:
            common += "\n用 todo.resolved_question 理解省略部分，以 todo.goal 原话为准。只依据本次提供的资料和事实。"
        todo["background_only"] = bool(todo["events_m"]) and all(not h["applicable_events"] for h in hits)
        # 兼项分别核对。通用原理不能替代某个项目缺失的专项依据。
        todo["missing_events_m"] = [event for event in todo["events_m"]
                                    if not any(event in hit["applicable_events"] for hit in hits)]
        evidence = {hit["id"]: {"evidence_id": hit["id"], "title": hit["title"], "locator": hit["locator"],
                                "heading": hit["heading"], "ocr": _is_ocr(hit),
                                "text": hit["excerpt"], "scope": hit["scope"], "applicable_events": hit["applicable_events"]} for hit in hits}
        answer_input = {"todo": _model_todo(todo), "user_input": question, "evidence": list(evidence.values())}
        if facts:
            answer_input.update(facts=facts, fact_details=details)
        draft = self._checked_reply(tools, model, todo, common + "\n" + skill.prompt("answer", topics),
                                    answer_input, seconds, lambda reply: _draft_claims(reply, evidence, facts))
        if draft is None:
            return _safety_report
        claims, incomplete = draft
        if len(todo["events_m"]) > 1:
            # 兼项分别核对。若文字点名某个项目，其引文必须明确适用该项目。
            scoped = [claim for claim in claims if all(
                any(event in evidence[ref]["applicable_events"] for ref in claim["evidence_ids"])
                for event in target_events(claim["text"]) if event in todo["events_m"])]
            incomplete = incomplete or len(scoped) != len(claims)
            claims = scoped
        seconds = enter("verifying")
        if claims:
            # 两次模型调用之间也可能撤回资料。复核前重读权限，避免重新发送已撤回的片段。
            with connect(self.db_path) as db:
                db.begin()
                if _paused(db):
                    return lambda db: _paused_report()
                if snapshot and not tools.read("query_activities", db)["valid"]:
                    return _changed
                permitted = {hit["id"] for hit in tools.read("check_citations", db)["hits"]}
            retained = [claim for claim in claims if permitted.issuperset(claim["evidence_ids"])]
            incomplete = incomplete or len(retained) != len(claims)
            claims = retained
        if claims:
            # 复核只收到待审结论和其引用的获准原文。
            cited = dict.fromkeys(ref for claim in claims for ref in claim["evidence_ids"])
            constraints = {key: todo[key] for key in ("goal", "resolved_question", "current_step", "completed_steps", "open_items",
                                                         "events_m", "phase", "background_only",
                                                         "missing_events_m", "repetitions_m", "pace_m") if key in todo}
            review_input = {"todo": constraints, "claims": claims, "evidence": [evidence[ref] for ref in cited]}
            if facts:
                refs = dict.fromkeys(ref for claim in claims for ref in claim["fact_ids"])
                review_input["facts"] = {ref: facts[ref] for ref in refs}
                review_input["fact_details"] = {ref: details[ref] for ref in refs}
            supported = self._checked_reply(tools, model, todo, common + "\n" + skill.prompt("verify", topics),
                                            review_input, seconds, lambda reply: _supported(reply, claims))
            if supported is None:
                return _safety_report
            tools.lease.checkpoint["review"] = {"checked": len(claims), "supported": len(supported)}
        else:
            supported = []
        return lambda db: self._publish_answer(tools, db, supported, model.name, incomplete or len(supported) != len(claims),
                                               todo["background_only"], todo["missing_events_m"])

    @staticmethod
    def _publish_answer(tools: AgentTools, db: Connection, claims: list[dict], name: str, incomplete: bool,
                        background: bool, missing_events: list[int]) -> dict:
        """在结案事务里重读原文，只有引用仍全部有效的已核对结论可以发布。"""
        if _paused(db):
            return _paused_report()
        checked = {hit["id"]: hit for hit in tools.read("check_citations", db)["hits"]}
        valid = [claim for claim in claims if all(ref in checked for ref in claim["evidence_ids"])]
        if not valid:
            # 结论未通过时仍可查看当前获准的原文。已经撤回或修改的片段不能再次展示。
            if checked:
                return _report("找到了相关原文，但没有结论通过出处复核。可展开下方资料查看。",
                               hits=list(checked.values()))
            return _report("引用资料已更新或撤回，请重新提问。")
        refs = {ref: number for number, ref in enumerate(
            dict.fromkeys(ref for claim in valid for ref in claim["evidence_ids"]), start=1)}
        summary = "\n\n".join(claim["text"] + " " + " ".join(f"[{refs[ref]}]" for ref in claim["evidence_ids"])
                              for claim in valid)
        missing = ("部分问题缺少可核对的依据。",) if incomplete or len(valid) != len(claims) else ()
        if missing_events and not background:
            missing += ("缺少专项依据的项目为" + "、".join(f"{event} 米" for event in missing_events) + "。",)
        if background:
            missing += ("仅找到通用原理，无法确认适用于指定比赛项目。",)
        return _report(summary, outcome="partial" if missing else "answered", missing=missing,
                       hits=[checked[ref] for ref in refs], model_name=name)

    def get(self, job_id: str, choice_page: int = 1) -> dict | None:
        """读取可公开结果，并按当前权限重查出处。已撤回内容不能从旧任务取回。"""
        job = self.jobs.get(job_id)
        if not job or not job["result"]:
            return job
        result = job["result"]
        stored = dict(result)
        result.pop("_audit", None)
        epoch = result.pop("_epoch", None)
        snapshots = result.pop("_evidence", [])
        if job["state"] != "succeeded":
            job["result"] = {"final_report": result.get("final_report", {})}
            return job
        with connect(self.db_path) as db:
            db.begin()
            if _paused(db):
                job["result"] = {"final_report": _paused_report()["final_report"]}
                return job
            pending = result.pop("_selection", None)
            clarification = result.pop("_clarification", None)
            confirmation = pending or clarification
            if ((epoch is not None and epoch != safety(db)["epoch"])
                    or (confirmation and (epoch is None or confirmation["expires"] <= stamp(now_utc())))):
                job["result"] = {"final_report": _changed(db)["final_report"]}
                return job
            if confirmation:
                result.update(consent=consent_for(confirmation["policy"], epoch, job_id),
                              analysis_model=confirmation["recipient"], fields=confirmation["fields"])
            if clarification:
                result["safety_question"] = True
            snapshot = result.pop("_session", None)
            visible = [snapshot] if snapshot else []
            if pending:
                # 分页只返回这一屏的本机摘要。翻页沿用原始范围，不重跑模型。
                count = len(pending["choices"])
                pages = (count + MAX_CHOICES - 1) // MAX_CHOICES
                page = max(1, min(choice_page, pages))
                choices = pending["choices"][(page - 1) * MAX_CHOICES:page * MAX_CHOICES]
                visible = [c["snapshot"] for c in choices]
                result["choices"] = [{"activity_id": c["snapshot"]["activity_id"], "label": c["label"]}
                                     for c in choices]
                result.update(choice_page=page, choice_pages=pages)
            try:
                tools = AgentTools.history(db, job_id, stored, visible)
                if visible and not tools.read("query_activities", db)["valid"]:
                    raise ToolDenied("stale_snapshot")
                checked = tools.read("check_citations", db)["hits"]
            except ToolDenied:
                job["result"] = {"final_report": _changed(db)["final_report"]}
                return job
        if len(checked) != len(snapshots):
            job["result"] = {"final_report": _report("引用资料已更新或撤回，请重新提问。")["final_report"]}
            if snapshot and "observations" in result:
                job["result"]["observations"] = result["observations"]
        else:
            result["citations"] = [self._citation(hit, number) for number, hit in enumerate(checked, start=1)]
        return job

    @staticmethod
    def _citation(hit: dict, number: int) -> dict:
        """展示已获准的原文。扫描识别内容单独提醒，便于对照书页。"""
        return {"number": number, "title": hit["title"], "locator": hit["locator"], "heading": hit["heading"],
                "excerpt": hit["excerpt"], "kind": "ocr" if _is_ocr(hit) else "source"}


def _is_ocr(hit: dict) -> bool:
    """本项目的扫描书页有 PDF 页号，未人工确认的页文按识别结果展示。"""
    return "pdf_page" in hit and hit["evidence_status"] != "verified"
