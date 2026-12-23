"""为意图识别准备未摘要问答和旧摘要，核对改写是否保留本轮明确条件。"""

import json
import re
from dataclasses import dataclass, field

from racecoach.application.agent_tools import AgentTools, ToolDenied
from racecoach.domain.knowledge import distance_roles, target_events
from racecoach.domain.session_analysis import needs_heart_rate
from racecoach.storage.conversations import prior_turns, summary_state
from racecoach.storage.database import Connection, Row
from racecoach.storage.sync_jobs import digest

# 与完整请求相同，按 UTF-8 字节保守估计。这里是软目标，最新一轮优先完整保留。
RECENT_BUDGET = 2000
_PHASE = re.compile(r"赛前|赛后|准备期|比赛期|过渡期|基础期|专项期|恢复期|减量期")
_NEGATIVE = re.compile(r"(?:不要|不是|不考虑|不做|不能|不练|避免|排除|并非)[^，。！？,;；\s]*")
_DEPENDENT = re.compile(r"它|这个|那个|上述|前面|刚才|上次|上轮|上一堂|这堂|那堂|其中|同样|^那.{0,10}呢")


@dataclass
class History:
    """一份可重读的会话快照。编号、版本与引用校验值留在本机。"""

    state: Row | None
    pending: list[dict] = field(default_factory=list)
    recent: list[dict] = field(default_factory=list)
    refs: dict = field(default_factory=dict)
    earlier: list[tuple[int, list[dict]]] = field(default_factory=list)
    summary: dict = field(default_factory=dict)
    early_sources: dict = field(default_factory=dict)
    sources: dict = field(default_factory=dict)

    def routing_turns(self) -> list[dict]:
        """按时间交给改写步骤。摘要已覆盖的原文在读取时就已排除。"""
        return [*self.pending, *self.recent]

    def fingerprint(self) -> str:
        """后续步骤只核对会影响识别的输入，不因本轮选课追加了消息就失效。"""
        return digest([self.pending, self.recent, self.refs, self.summary, self.sources])


def _allowed(db: Connection, row: Row, policy: str, zone: str) -> tuple[dict, dict | None] | None:
    """复查原任务的接收方、安全状态、资料和训练版本，不合格的结果不能再次外发。"""
    result = json.loads(row["result_json"] or "{}")
    report = result.get("final_report", {})
    audit = result.get("_audit", {})
    if (not policy or audit.get("history_policy") != policy or audit.get("timezone") != zone
            or report.get("outcome") not in {"answered", "partial", "clarify", "facts"}):
        return None
    snapshot = result.get("_session")
    try:
        check = AgentTools.history(db, row["id"], result, [snapshot] if snapshot else [])
        if snapshot and not check.read("query_activities", db)["valid"]:
            return None
        if check.read("check_citations", db)["rejected"]:
            return None
    except ToolDenied:
        return None
    item = {"today": audit["today"], "question": row["content"]}
    if audit.get("events_m"):
        item["events_m"] = audit["events_m"]
    if snapshot:
        item["day"] = snapshot["local_date"]
    elif report["outcome"] == "clarify" or (result.get("model_notice") and result.get("_evidence")):
        item["answer"] = report["summary"]
    else:
        return None
    return item, snapshot


def read_history(db: Connection, task: str, policy: str, zone: str, *, prepare: bool = False) -> History:
    """读取尚未摘要的有效轮次，复查摘要来源。仅准备压缩时额外生成带消息编号的输入。"""
    state = summary_state(db, task)
    history = History(state)
    if not state:
        return history
    until = state["summarized_until"]
    stored = json.loads(state["summary_json"] or "{}")
    # 若覆盖位置或保存的结构遭破坏，不把残缺摘要发给模型，保留近期问答继续处理。
    checksum = stored.pop("checksum", None)
    if checksum != digest([state["id"], until, stored]):
        stored = {}
    old = stored.get("sources", {})
    sequences = tuple({meta[0] for meta in old.values()})
    used = 0
    boundary = False
    for row in prior_turns(db, task, until, sequences):
        last = row["last_seq"]
        # 无答案和寒暄不作为训练依据，也不截断同一授权下的有效前文。
        # 仅本机、授权切换和失效引用仍由 _allowed 阻断。
        result = json.loads(row["result_json"] or "{}")
        audit = result.get("_audit", {})
        if (last > until and policy and audit.get("history_policy") == policy
                and audit.get("timezone") == zone and not result.get("_evidence")
                and not result.get("_session") and result.get("final_report", {}).get("outcome")
                in {"failed", "knowledge_gap", "smalltalk"}):
            continue
        checked = _allowed(db, row, policy, zone)
        if not checked:
            # 不跨过已撤回的资料或仅本机消息拼接更早的话题。
            history.sources.clear()
            return history
        item, snapshot = checked
        signature = digest([row["id"], row["content"], row["result_json"]])
        first_id, last_id = f"M{row['first_seq']}", f"M{last}"
        if last <= until:
            for mid in (first_id, last_id):
                if old.get(mid) == [last, signature]:
                    history.sources[mid] = old[mid]
            continue
        size = len(json.dumps(item, ensure_ascii=False).encode())
        if not boundary and len(history.recent) < 3 and (not history.recent or used + size <= RECENT_BUDGET):
            if snapshot:
                ref = f"S{len(history.refs) + 1}"
                history.refs[ref] = snapshot
                item["session_ref"] = ref
            history.recent.insert(0, item)
            used += size
            continue
        boundary = True
        history.pending.insert(0, item)
        if prepare:
            # 摘要没有临时课号和训练指标。消息编号使用本会话序号，不向模型发送数据库主键。
            messages = [{"id": first_id, "role": "user", **item}]
            answer = messages[0].pop("answer", None)
            if answer:
                messages.append({"id": last_id, "role": "assistant", "answer": answer})
            history.earlier.append((last, messages))
            history.early_sources.update({m["id"]: [last, signature] for m in messages})
    if old and old == history.sources:
        history.summary = stored["summary"]
    else:
        history.sources.clear()
    return history


def clarification(data: dict, history: list[dict]) -> str:
    """只允许简短的对象选择问题。异常输出、建议和外部链接改用固定追问。"""
    text = data.get("clarification_question")
    if data.get("missing_fields") == ["day"]:
        return "请说明想分析哪一天的训练，例如“分析昨天的跑步课”。"
    if (history and isinstance(text, str) and re.fullmatch(r"你[^。！？?!；;：:\n]{2,70}[？?]", text)
            and "还是" in text and not re.search(r"建议|应该|必须|https|密码|密钥", text)):
        return text
    return "请说明你指的训练主题或具体哪堂课。"


def positive_scope(text: str) -> str:
    """过滤明确否定的项目或阶段，仅用于提取筛选条件，原文仍完整交给安全判断和回答。"""
    return re.sub(r"(?:不是|并非|不考虑|排除|不要|不练)\s*(?:备战|备赛|主项)?\s*"
                  rf"(?:\d+\s*(?:米|公里|千米|km|m|k)|{_PHASE.pattern})",
                  " ", text, flags=re.I)


def resolve(question: str, data: dict, history: list[dict], queries: list[str],
            events: list[int], phase: str | None, summary: dict | None = None) -> tuple[str, list[str], list[int], str | None] | None:
    """返回可用问题和检索条件。错误改写不能覆盖明确原话，无法独立理解时返回空以便追问。"""
    raw = data.get("resolved_question")
    dependent = bool(_DEPENDENT.search(question))
    if not history and not summary:
        if re.fullmatch(r"(?:那|那么)?(?:怎么|怎样|如何)?(?:提高|提升|改善)?(?:它|这个|那个|那项)?(?:呢|吗)?[?？。]*", question) and dependent:
            return None
        return question, queries, events, phase

    valid = isinstance(raw, str) and 0 < len(raw.strip()) <= 4000 and "\0" not in raw
    text = raw.strip() if valid else question
    if dependent and (not valid or text == question) and not data.get("session_ref"):
        return None
    scope = positive_scope(question)
    rewrite_scope = positive_scope(text)
    original = distance_roles(scope)
    rewritten = distance_roles(rewrite_scope)
    stated = target_events(scope)
    sources = " ".join([scope, *(positive_scope(item["question"]) for item in history)])
    known_events = set(distance_roles(sources)["events_m"])
    # 摘要可说明此前谈论的项目，假设、建议与未解决的问题不能替用户确定比赛目标。
    for key in ("topics", "user_constraints"):
        for item in (summary or {}).get(key, []):
            known_events.update(target_events(positive_scope(item["text"])))
    for item in history:
        known_events.update(item.get("events_m", []))
    phases = _PHASE.findall(scope)
    # 当前明确的项目优先。单趟距离和配速参照不得变成比赛项目。
    quantities = re.findall(r"\d+(?:\.\d+)?\s*(?:个|组|圈|次|趟|米|秒|分钟|公斤|%)", question)
    conflict = (any(value.replace(" ", "") not in text.replace(" ", "") for value in quantities)
                or any(values and values != rewritten[key] for key, values in original.items())
                or not set(rewritten["events_m"]).issubset(known_events)
                or any(word not in text for word in _NEGATIVE.findall(question))
                or (needs_heart_rate(text) and not needs_heart_rate(question) and data.get("route") == "diagnosis")
                or (phases and set(_PHASE.findall(rewrite_scope)) != set(phases))
                or (phase and phases and not any(word in phase for word in phases)))
    if conflict:
        if dependent:
            return None
        # 不把错误改写产生的词和阶段继续交给检索。
        return question, [], stated, phases[0] if len(phases) == 1 else None
    selected = stated or target_events(rewrite_scope)
    if not selected and text != question and scope == question and not any(rewritten.values()):
        selected = [event for event in events if event in known_events]
    # 模型给出的搜索词也可能夹带别的项目。
    terms = [q for q in queries if not set(target_events(q)) - set(selected)
             and not (phases and set(_PHASE.findall(q)) - set(phases))]
    if text == question and not phases and phase and phase not in question:
        phase = None
    return text, terms, selected, phases[0] if len(phases) == 1 else phase
