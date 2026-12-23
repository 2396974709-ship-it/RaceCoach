"""接收训练问题，并和高驰同步共用任务状态查询地址。"""

import asyncio
import logging
import re
from contextlib import asynccontextmanager, suppress
import pymysql
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from racecoach.api.http_support import PRIVATE_HEADERS, problem, same_origin, submission_key
from racecoach.application.coach_chat import CoachChat
from racecoach.storage import conversations
from racecoach.storage.chat_safety import ChatConflict, manual_safety
from racecoach.storage.sync_jobs import SyncJobs

_MAX_BODY_BYTES = 50_000  # 4000 个字符全部用 JSON 的 Unicode 转义表示也能提交。


class ChatRequest(BaseModel):
    """初次提问确认接收方，继续时提交原任务和一个选项。用户可选择只搜本机。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    text: str = Field(min_length=1, max_length=4000)
    conversation_id: str | None = Field(None, pattern=r"^[0-9a-f]{32}$")
    previous_job_id: str | None = Field(None, pattern=r"^[0-9a-f]{32}$")
    activity_id: str | None = Field(None, min_length=1, max_length=128)
    consent: str | None = Field(None, pattern=r"^[0-9a-f]{64}$")
    safety_answer: Literal["current", "past", "quote", "uncertain"] | None = None
    local_only: bool = Field(False, strict=True)


class SafetyRequest(BaseModel):
    """用户点击时看到的安全版本。旧页面不能解除后来发生的暂停。"""

    model_config = ConfigDict(extra="forbid")
    epoch: int = Field(ge=0, strict=True, le=2**63 - 1)


def chat_router(db_path: Path) -> APIRouter:
    """登记问答提交和任务查询，按任务类型返回各自已核准公开的字段。"""
    chat = CoachChat(db_path)

    async def recover():
        """服务启动后找回中断的问答，定期清理过期确认。多进程由数据库任务锁去重。"""
        while True:
            try:
                ids = await run_in_threadpool(chat.jobs.recoverable)
                for job_id in ids:
                    await run_in_threadpool(chat.run, job_id)
            except (pymysql.Error, OSError, ValueError) as error:
                # 暂时连不上本机库时下轮再查，日志不记录问题、连接配置或模型正文。
                logging.getLogger(__name__).warning("问答恢复暂时失败 %s", type(error).__name__)
            await asyncio.sleep(15)

    @asynccontextmanager
    async def lifespan(app):
        """后台检查跟随服务生命周期，关闭后不再领取新任务。"""
        task = asyncio.create_task(recover())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    router = APIRouter(prefix="/api/v1", lifespan=lifespan)
    coros_jobs = SyncJobs(db_path)

    def conversation_response(request: Request, action, *args):
        """统一检查本机来源，历史数据不进入浏览器缓存，存储错误不暴露内部细节。"""
        if (request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}
                or (request.method != "GET" and not same_origin(request))):
            return problem(request, 403, "invalid_origin", "请从本机页面操作。")
        try:
            data = action(db_path, *args)
            return JSONResponse(data, headers=PRIVATE_HEADERS)
        except LookupError:
            return problem(request, 404, "conversation_missing", "对话不存在或已删除。")
        except ChatConflict as error:
            return problem(request, 409, "conversation_conflict", str(error))
        except (pymysql.Error, ValueError):
            return problem(request, 503, "conversation_error", "暂时无法访问对话，请重试。")

    @router.post("/conversations")
    def new_conversation(request: Request):
        """创建空会话，重试沿用浏览器生成的提交编号。"""
        key = submission_key(request)
        if not key:
            return problem(request, 422, "missing_idempotency_key", "缺少有效的提交编号。")
        return conversation_response(request, conversations.create, key, request.state.request_id)

    @router.get("/conversations")
    def recent(request: Request, page: int = Query(1, ge=1, le=10**8), limit: int = Query(20, ge=1, le=50)):
        """分页列出会话标题，不返回问题全文或摘要。"""
        return conversation_response(request, conversations.recent, page, limit)

    def visible_history(path: Path, cid: str, before: int, limit: int) -> dict:
        """复用公开任务读取检查权限。待确认时由原任务接口重新签发可用选项。"""
        data = conversations.history(path, cid, before, limit)
        for message in data["messages"]:
            pending = message.pop("pending")
            question = message.pop("question")
            if question is None:
                continue
            job = chat.get(message["job_id"])
            if not job:
                raise LookupError()
            result = job.get("result") or {}
            if result.get("choices") or result.get("safety_question") or message["role"] == "user":
                message["resume_question"] = question
            else:
                message["job"] = job
                # 换绑账号或暂停后选项不可再展示，但仍允许用户撤销等待。
                if pending and result.get("final_report", {}).get("outcome") != "expired":
                    message["can_cancel"] = True
        return data

    @router.get("/conversations/{cid}/messages")
    def messages(request: Request, cid: str, before_seq: int = Query(2**63-1, ge=1, le=2**63-1),
                 limit: int = Query(20, ge=1, le=50)):
        """向前读取一页消息，返回顺序与页面一致。"""
        return conversation_response(request, visible_history, cid, before_seq, limit)

    @router.delete("/conversations/{cid}")
    def remove(request: Request, cid: str):
        """只删除用户确认时看到的版本，不能覆盖另一标签页的新消息。"""
        version = request.headers.get("if-match", "").strip('"')
        if not re.fullmatch(r"[1-9][0-9]{0,18}", version):
            return problem(request, 422, "invalid_version", "请提供对话版本。")
        return conversation_response(request, conversations.delete, cid, int(version))

    @router.get("/chat/settings")
    def settings(request: Request):
        """返回当前接收方和暂停状态，禁止浏览器缓存旧授权。"""
        if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
            return problem(request, 403, "invalid_origin", "请从本机页面查看。")
        try:
            return JSONResponse(chat.settings(), headers=PRIVATE_HEADERS)
        except pymysql.Error:
            return problem(request, 503, "chat_storage_error", "暂时无法读取问答设置。")

    @router.post("/safety/{action}")
    def change_safety(action: Literal["pause", "resume"], form: SafetyRequest, request: Request):
        """暂停、解除只接受本机同源操作。重试同一提交不会重复增加版本。"""
        if not same_origin(request):
            return problem(request, 403, "invalid_origin", "请从本机页面操作。")
        key = submission_key(request)
        if not key:
            return problem(request, 422, "missing_idempotency_key", "缺少有效的提交编号。")
        try:
            state = "paused" if action == "pause" else "clear"
            result = manual_safety(db_path, state, form.epoch, key, request.state.request_id)
            return JSONResponse(result, headers=PRIVATE_HEADERS)
        except ChatConflict as error:
            return problem(request, 409, "safety_conflict", str(error))
        except pymysql.Error:
            return problem(request, 503, "chat_storage_error", "状态未确认，请刷新后查看。")

    @router.post("/chat")
    async def submit(request: Request, tasks: BackgroundTasks):
        """登记一次本机页面提问，回传任务编号，再启动后台查资料。"""
        if not same_origin(request):
            return problem(request, 403, "invalid_origin", "请从 RaceCoach 本地页面提交问题。")
        key = submission_key(request)
        if not key:
            return problem(request, 422, "missing_idempotency_key", "缺少有效的提交编号，请重新发送问题。")
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            return problem(request, 415, "invalid_content_type", "请以 JSON 提交问题。")
        body = bytearray()
        async for part in request.stream():
            if len(body) + len(part) > _MAX_BODY_BYTES:
                return problem(request, 413, "chat_too_large", "问题太长，请缩短后再发送。")
            body.extend(part)
        try:
            form = ChatRequest.model_validate_json(body)
            answers = int(bool(form.activity_id)) + int(bool(form.safety_answer))
            if answers != int(bool(form.previous_job_id)) or (form.local_only and answers):
                raise ValueError()
            question = form.text
            if "\0" in question:
                raise ValueError()
        except ValueError:
            return problem(request, 422, "invalid_chat", "请输入 1 到 4000 个字符的有效问题。")
        try:
            purpose = "analysis" if form.activity_id else "clarification" if form.safety_answer else "question"
            policy = None if form.local_only else (await run_in_threadpool(chat.policy, purpose, question))["policy"]
            accepted = await run_in_threadpool(
                chat.jobs.submit, question, key, request.state.request_id, form.previous_job_id,
                form.activity_id, safety_answer=form.safety_answer, policy=policy,
                consent=form.consent, local_only=form.local_only, conversation_id=form.conversation_id)
        except LookupError:
            return problem(request, 404, "conversation_missing", "对话不存在或已删除。")
        except ChatConflict as error:
            return problem(request, 409, "idempotency_conflict", str(error))
        except pymysql.Error:
            return problem(request, 503, "chat_storage_error", "暂时无法保存本机问答，请重试。")
        tasks.add_task(chat.run, accepted["job_id"])
        return JSONResponse(accepted, status_code=202, headers=PRIVATE_HEADERS)

    @router.post("/chat/{job_id}/cancel")
    def cancel(job_id: str, request: Request):
        """取消指定问答或撤回待选项。任务编号本身保证重复取消不会产生新操作。"""
        if not same_origin(request):
            return problem(request, 403, "invalid_origin", "请从本机页面取消问答。")
        try:
            if not re.fullmatch(r"[0-9a-f]{32}", job_id) or not chat.jobs.cancel(job_id):
                return problem(request, 409, "not_pending", "该问答已结束或不存在，请查看最新结果。")
            return JSONResponse({"state": "canceled"}, headers=PRIVATE_HEADERS)
        except pymysql.Error:
            return problem(request, 503, "chat_storage_error", "取消结果未确认，请重新查看。")

    @router.get("/jobs/{job_id}")
    def job_status(job_id: str, request: Request, tasks: BackgroundTasks, choice_page: int = 1):
        """返回本机问答或现有高驰任务的公开状态。排队任务可在服务重启后重新领取。"""
        if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
            return problem(request, 403, "invalid_origin", "请从 RaceCoach 本地页面查看任务。")
        job = None
        try:
            if re.fullmatch(r"[0-9a-f]{32}", job_id):
                job = chat.get(job_id, choice_page) or coros_jobs.get(job_id)
        except (pymysql.Error, ValueError):
            return problem(request, 503, "job_storage_error", "暂时无法读取本机任务，请重试。")
        if job is None:
            return problem(request, 404, "job_not_found", "找不到本次任务。")
        if job.get("stage") == "queued":
            tasks.add_task(chat.run, job_id)
        return JSONResponse(job, headers=PRIVATE_HEADERS)

    return router
