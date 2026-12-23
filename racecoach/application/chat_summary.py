"""把早期完整问答滚动整理成一份摘要。原始消息不改动，失败时优先保证当前问答。"""

import json

import pymysql

from racecoach.adapters.chat_model import ChatModelError, OUTPUT_TOKENS, SUMMARY_TOKENS, MAX_CALL_SECONDS
from racecoach.application.chat_context import MAX_CALLS, ContextChanged, capacity_tokens, input_limit, request_size
from racecoach.application.chat_history import History, read_history
from racecoach.application.skills import SkillError
from racecoach.storage.chat_jobs import active_stage
from racecoach.storage.conversations import save_summary
from racecoach.storage.database import connect
from racecoach.storage.sync_jobs import digest, encode

HISTORY_LIMIT = 4000
NEW_CONTENT = 1500
TURN_LIMIT = 8
_FIELDS = {"topics", "user_constraints", "discussion_summary", "open_questions", "uncertainties"}


def should_summarize(history: History, instruction: str, routing: dict, capacity: int) -> bool:
    """分别判断历史总量、新增可整理量、轮数和完整输入。只剩近期原文时绝不调用。"""
    if not history.earlier:
        return False
    count = len(history.earlier) + len(history.recent)
    if count > TURN_LIMIT:
        return True
    # 此处按对话内容估算，临时来源编号及分组包装只计入实际摘要请求。
    older = [{k: v for msg in messages for k, v in msg.items() if k not in ("id", "role")}
             for _, messages in reversed(history.earlier)]
    extra = sum(len(json.dumps(turn, ensure_ascii=False).encode()) for turn in older)
    uncompressed = {**routing, "history": older + history.recent}
    if history.summary:
        uncompressed["summary"] = history.summary
    total = extra + sum(len(json.dumps(turn, ensure_ascii=False).encode()) for turn in history.recent)
    if history.summary:
        total += len(json.dumps(history.summary, ensure_ascii=False).encode())
    return ((total >= HISTORY_LIMIT and extra >= NEW_CONTENT)
            or request_size(instruction, uncompressed) > input_limit(capacity, OUTPUT_TOKENS))


def summary_input(history: History, prompt: str, capacity: int) -> tuple[dict, int]:
    """从最早的未整理轮次起装入连续完整问答，返回请求和最后纳入的助手序号。"""
    limit = input_limit(capacity, SUMMARY_TOKENS)
    data = {"previous_summary": history.summary, "messages": []}
    until = 0
    for last, messages in reversed(history.earlier):
        data["messages"].extend(messages)
        if request_size(prompt, data) > limit:
            del data["messages"][-len(messages):]
            break
        until = last
    return data, until


def validated(result: dict, history: History, request: dict) -> dict | None:
    """限定五组短文本和本次可引用的消息。拒绝无来源、越界、空白及超长摘要。"""
    if not isinstance(result, dict) or set(result) != _FIELDS:
        return None
    if len(encode(result).encode()) > SUMMARY_TOKENS:
        return None
    allowed = {**history.sources, **{msg["id"]: history.early_sources[msg["id"]] for msg in request["messages"]}}
    used = {}
    for entries in result.values():
        if not isinstance(entries, list):
            return None
        for item in entries:
            if not isinstance(item, dict) or set(item) != {"text", "source_ids"}:
                return None
            text, ids = item["text"], item["source_ids"]
            if not isinstance(text, str) or not text.strip() or "\0" in text or not isinstance(ids, list) or not ids:
                return None
            for mid in ids:
                if not isinstance(mid, str) or mid not in allowed:
                    return None
                used[mid] = allowed[mid]
    if not used or not used.keys() & history.early_sources.keys():
        return None
    return {"summary": result, "sources": used}


def prepare(jobs, tools, skills, model, todo: dict, routing: dict, instruction: str,
            history: History, seconds: float) -> History:
    """本轮最多尝试一次。发送前持久化次数，模型调用不占数据库锁，写入前复查原始输入。"""
    lease = tools.lease
    progress = lease.checkpoint
    requests = progress.setdefault("requests", {})
    # 接续选择、重启和已经发送过识别请求的任务不能重复获得压缩机会。
    if (not history.earlier or lease.inputs.get("previous_job_id") or "summary" in requests
            or "routing" in requests or progress["calls"] + 4 > MAX_CALLS or seconds <= 20):
        return history
    capacity = capacity_tokens()
    if not should_summarize(history, instruction, routing, capacity):
        return history
    try:
        prompt = skills.summary_prompt(lease.job_id)
    except SkillError:
        return history
    data, until = summary_input(history, prompt, capacity)
    if not until or not tools.authorized():
        return history
    requests["summary"] = {"hash": digest([prompt, data]), "model": model.name,
                           "input_bytes": request_size(prompt, data), "measurement": "utf8_bytes",
                           "status": "attempted"}
    progress["calls"] += 1
    # 沿用识别步骤的执行资格和任务板。即使网络超时或中断，也不释放本次尝试。
    left = jobs.advance(lease, "routing", todo)
    task, zone = lease.inputs["task_id"], lease.inputs["timezone"]
    policy = progress["history_policy"]
    try:
        if left <= 15:
            return history
        # 发送前再次检查状态，不能把准备材料期间已撤回的内容交给模型。
        with connect(jobs.db_path) as db:
            db.begin()
            current = read_history(db, task, policy, zone, prepare=True)
            if active_stage(db, lease) != "routing" or not tools.authorized():
                raise ContextChanged()
            if (current.state != history.state or current.summary != history.summary
                    or current.early_sources != history.early_sources):
                requests["summary"]["status"] = "discarded"
                return current
        reply = model.complete(prompt, data, min(MAX_CALL_SECONDS, left - 15))
        value = validated(reply, history, data)
        if value and tools.authorized():
            with connect(jobs.db_path) as db:
                db.begin_write()
                if active_stage(db, lease) != "routing":
                    raise ContextChanged()
                current = read_history(db, task, policy, zone, prepare=True)
                # 旧摘要和本批输入均须保持有效，资料撤回不会改变会话版本，必须另行核对。
                if (current.state == history.state and current.summary == history.summary
                        and current.early_sources == history.early_sources
                        and save_summary(db, history.state, until, value)):
                    requests["summary"]["status"] = "saved"
        if requests["summary"]["status"] != "saved":
            requests["summary"]["status"] = "discarded"
    except (ChatModelError, OSError, ValueError, pymysql.Error):
        requests["summary"]["status"] = "failed"
    # 包括写入结果不明确的情况，始终以重新读取且仍有权使用的版本为准。
    with connect(jobs.db_path) as db:
        db.begin()
        return read_history(db, task, policy, zone)
