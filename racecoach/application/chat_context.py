"""统一管理问答的输入长度、调用额度和中断恢复。临时结果只存在本次任务内。"""

import json
import logging
import os

from racecoach.adapters.chat_model import ChatModelError, MAX_CALL_SECONDS, OUTPUT_TOKENS, output_limit
from racecoach.storage.chat_jobs import ChatJobs, ChatLease
from racecoach.storage.sync_jobs import digest

MAX_CALLS = 5
# 识别后至少留出生成、复核各一次。按阶段保留执行时间，网络等待不能占满全部额度。
_RESERVED = {"routing": 2, "answering": 1, "verifying": 0}
_NEXT = {"routing": "resolve_route", "answering": "validate_claims", "verifying": "publish"}


class ContextLimit(ChatModelError):
    """关键资料无法完整放入一次请求，停止发送并提示缩小范围。"""


class ContextChanged(Exception):
    """恢复时发现模型、提示词、事实或证据与中断前不同。"""


def capacity_tokens(*, planning: bool = False) -> int:
    """读取模型窗口，非法配置沿用问答的可展示错误。"""
    try:
        return int(os.getenv("RACECOACH_CONTEXT_TOKENS", "56000" if planning else "32000"))
    except ValueError:
        raise ChatModelError("模型容量配置错误。", help_text="请检查模型上下文容量配置。") from None


def input_limit(capacity: int, output: int, *, planning: bool = False) -> int:
    """给本步骤输出和消息包装留出空间后，问答最多 24,000 字节，排课最多 48,000 字节。"""
    return min(48000 if planning else 24000, capacity - output - 2000)


def request_size(instruction: str, data: dict) -> int:
    """与实际 JSON 发送方式一致，以 UTF-8 字节保守估算，另留消息包装空间。"""
    return len(instruction.encode()) + len(json.dumps(data, ensure_ascii=False).encode()) + 128


def plan_input_limit() -> int:
    """所有备赛步骤共享输入上限，按实际配置扣除输出和消息预留。"""
    return input_limit(capacity_tokens(planning=True), OUTPUT_TOKENS, planning=True)


def check_plan_request(instruction: str, data: dict) -> int:
    """核对最终请求的 UTF-8 估算字节。超限时仅记录各部分大小，不记录运动员资料或原文。"""
    size = request_size(instruction, data)
    limit = plan_input_limit()
    if size > limit:
        # 分项与总量采用相同的 JSON 序列化方式，字段名、标点和消息包装单列。
        parts = {key: len(json.dumps(value, ensure_ascii=False).encode()) for key, value in data.items()}
        parts["prompt_bytes"] = len(instruction.encode())
        parts["overhead"] = size - sum(parts.values())
        stage = data.get("stage", "plan")
        logging.getLogger(__name__).warning("plan_limit stage=%s bytes=%d limit=%d parts=%s",
                                            stage, size, limit, parts)
        raise ContextLimit(f"{stage} 输入约 {size} 字节，超过计划上限 {limit} 字节，未发送。")
    return size


def fit_request(instruction: str, data: dict, capacity: int, output: int = OUTPUT_TOKENS, *, planning: bool = False) -> tuple[dict, int]:
    """返回完整请求和输入估算值。无可靠分词器时按 UTF-8 字节估算，另留消息包装空间。"""
    limit = input_limit(capacity, output, planning=planning)
    payload = {**data, "todo": dict(data["todo"])}
    for step in range(3):
        if step == 1 and payload.get("user_input") == payload["todo"].get("goal"):
            # 原问题仍在任务板第一项，不删改数字、否定词或用户指定的末趟。
            payload.pop("user_input", None)
        if step == 2:
            # 后端已经保留必要步骤，模型建议的同义表述可以省略。
            payload["todo"].pop("suggested_goal", None)
            payload["todo"].pop("suggested_steps", None)
        size = request_size(instruction, payload)
        if size <= limit:
            return payload, size
    # 连续摘要失败时可能积累许多轮。按完整轮次截取能放下的最长后缀，避免递归溢出。
    if payload.get("history"):
        turns = payload.pop("history")
        low, high = 1, len(turns)
        while low < high:
            middle = (low + high) // 2
            if request_size(instruction, {**payload, "history": turns[middle:]}) <= limit:
                high = middle
            else:
                low = middle + 1
        if low < len(turns):
            payload["history"] = turns[low:]
        size = request_size(instruction, payload)
        if size <= limit:
            return payload, size
    if payload.pop("summary", None):
        return fit_request(instruction, payload, capacity, output, planning=planning)
    raise ContextLimit("context_limit", help_text="问题和必要资料过长，请缩小提问范围。")


def complete_step(jobs: ChatJobs, tools, model, stage: str, todo: dict,
                  instruction: str, data: dict, seconds: float) -> dict:
    """只复用同一任务、同一步骤且输入完全一致的模型结果。结果仍走正常业务校验。"""
    payload, size = fit_request(instruction, data, capacity_tokens(), output_limit(data))
    lease = tools.lease
    reserve = _RESERVED[stage]
    if not isinstance(lease, ChatLease):
        raise ContextChanged()
    progress = lease.checkpoint
    if stage == "routing":
        progress["used_summary"] = "summary" in payload
        progress["history_count"] = len(payload.get("history", []))
    requests = progress.setdefault("requests", {})
    replies = progress.setdefault("replies", {})
    signature = digest([model.name, instruction, payload, tools.evidence, lease.inputs.get("snapshot")])
    if stage in requests and requests[stage]["hash"] != signature:
        raise ContextChanged()
    if stage in replies:
        return replies[stage]
    if progress["calls"] >= MAX_CALLS - reserve:
        raise ChatModelError("call_limit", help_text="本次问答的模型调用次数已用完，请重新提问。")
    if seconds <= reserve * 5:
        raise ChatModelError("time_limit", help_text="剩余时间不足以完成回答和复核，请重新提问。")
    if not tools.authorized():
        raise ContextChanged()
    # 先落库再发送。进程在收到结果前退出时，已发请求仍占用一次额度。
    requests[stage] = {"hash": signature, "input_bytes": size, "model": model.name}
    progress.update(calls=progress["calls"] + 1, next_step=stage)
    seconds = jobs.advance(lease, stage, todo)
    timeout = min(MAX_CALL_SECONDS, seconds - reserve * 5)
    if timeout <= 0:
        raise ChatModelError("time_limit", help_text="剩余时间不足以完成回答和复核，请重新提问。")
    response = model.complete(instruction, payload, timeout)
    # 仅暂存业务 JSON，不保存上游消息、思考过程、密钥或额外的响应字段。
    replies[stage] = {k: response[k] for k in ("schema_version", "status", "data", "reviews",
                                               "needs_safety_review") if k in response}
    progress["next_step"] = _NEXT[stage]
    jobs.advance(lease, stage, todo)
    return response
