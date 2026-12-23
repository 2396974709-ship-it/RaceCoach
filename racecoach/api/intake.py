"""训练补录接口。连接浏览器表单、版本校验及本地 MySQL 存储。"""

import logging
import re
import pymysql
from pathlib import Path
from typing import Annotated, TypeVar
from zoneinfo import ZoneInfoNotFoundError

from fastapi import APIRouter, Path as PathParameter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from racecoach.api.forms import form_body, write_key
from racecoach.api.http_support import PRIVATE_HEADERS, problem, same_origin
from racecoach.domain.combined import CombinedForm
from racecoach.domain.coros_data import ActivityKind
from racecoach.domain.intake import SAFE_INTEGER, IntakeError, ManualForm, SupplementForm, TrainingForm
from racecoach.storage.intake import IntakeStorage
from racecoach.storage.combined import CombinedStorage

LOG = logging.getLogger(__name__)
FORM = TypeVar("FORM", bound=TrainingForm)
ManualId = Annotated[str, PathParameter(pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")]
CorosId = Annotated[str, PathParameter(pattern=r"^[0-9a-f]{32}$")]


async def _form(request: Request, model: type[FORM]) -> FORM:
    """读取大小受限的 JSON。校验失败时返回字段提示，不回显表单原始内容。"""
    body = await form_body(request)
    try:
        return model.model_validate_json(body)
    except ValidationError as error:
        first = error.errors(include_input=False, include_context=False)[0]
        if first["loc"][-1:] == ("day",):
            raise IntakeError("请选择真实有效的训练日期。") from None
        if first["loc"][-1:] == ("distance",):
            raise IntakeError("请填写大于 0 的整数米数，或将距离留空。") from None
        raise IntakeError("表单的训练类型、版本或明细无效，请重新打开后检查。") from None


def _failure(request: Request, error: Exception) -> JSONResponse:
    """区分业务错误与数据库异常。数据库日志只记录请求编号和异常类别。"""
    if isinstance(error, IntakeError):
        return problem(request, error.status, error.code, str(error))
    LOG.error("训练记录操作失败 request_id=%s error=%s", request.state.request_id,
              type(error).__name__)
    return problem(request, 503, "training_storage_unavailable", "暂时无法读取或保存训练，请稍后重试。")


def intake_router(db_path: Path) -> APIRouter:
    """注册手动训练及高驰详情补充接口，使用同一本机档案和数据库。"""
    router = APIRouter(prefix="/api/v1/training")
    storage = IntakeStorage(db_path)
    combined = CombinedStorage(db_path)

    @router.get("/activities")
    def training_days(request: Request, offset: int = Query(0, ge=0, le=1_000_000_000),
                      limit: int = Query(7, ge=1, le=50), kind: ActivityKind | None = None,
                      days: int | None = Query(None, ge=1, le=366)):
        """按日期读取手动训练和当前账号已同步的训练。未绑定时只读取手动训练。"""
        try:
            page = storage.list_training_days(offset, limit, kind=kind, days=days)
            return JSONResponse(page, headers=PRIVATE_HEADERS)
        except (pymysql.Error, ValueError, ZoneInfoNotFoundError) as error:
            return _failure(request, error)

    @router.get("/combined/sources")
    def combined_sources(request: Request, ids: str = Query(max_length=1650)):
        """读取用户所选的活动及分圈，最多一次核对五十条。"""
        selected = ids.split(",")
        try:
            if not 2 <= len(selected) <= 50 or len(set(selected)) != len(selected) or any(
                not re.fullmatch(r"[a-f0-9]{32}", activity_id) for activity_id in selected
            ):
                raise IntakeError("请选择至少两条不同的高驰活动。")
            return JSONResponse(combined.sources(selected), headers=PRIVATE_HEADERS)
        except (pymysql.Error, ValueError) as error:
            return _failure(request, error)

    @router.get("/combined/{training_id}")
    def combined_detail(training_id: ManualId, request: Request):
        """读取已保存的组合训练、逐趟记录及当前高驰来源。"""
        try:
            return JSONResponse(combined.read(training_id), headers=PRIVATE_HEADERS)
        except (pymysql.Error, ValueError) as error:
            return _failure(request, error)

    @router.post("/combined/{training_id}/preview")
    async def combined_preview(training_id: ManualId, request: Request):
        """用正式计算口径试算整堂课，预览过程不写数据库。"""
        try:
            if not same_origin(request):
                raise IntakeError("请从本机 RaceCoach 页面预览。", "invalid_origin", 403)
            form = await _form(request, CombinedForm)
            return JSONResponse(await run_in_threadpool(combined.preview, training_id, form), headers=PRIVATE_HEADERS)
        except (pymysql.Error, ValueError) as error:
            return _failure(request, error)

    @router.put("/combined/{training_id}")
    async def combined_save(training_id: ManualId, request: Request):
        """确认或更新整堂训练，等待来源关系、正式版本和回执一起提交。"""
        try:
            key = write_key(request)
            form = await _form(request, CombinedForm)
            result = await run_in_threadpool(combined.save, training_id, form, key, request.state.request_id)
            return JSONResponse(result, headers=PRIVATE_HEADERS)
        except (pymysql.Error, ValueError) as error:
            return _failure(request, error)

    @router.delete("/combined/{training_id}")
    def combined_delete(training_id: ManualId, request: Request, version: int = Query(ge=1, le=SAFE_INTEGER)):
        """解除选定版本的归课，让来源活动恢复单独显示。"""
        try:
            result = combined.dissolve(training_id, version, write_key(request), request.state.request_id)
            return JSONResponse(result, headers=PRIVATE_HEADERS)
        except (pymysql.Error, ValueError) as error:
            return _failure(request, error)

    @router.get("/manual")
    def manual_list(request: Request, offset: int = Query(0, ge=0, le=1_000_000_000),
                    limit: int = Query(20, ge=1, le=50)):
        """返回一页已确认的手工课、下页位置及档案时区，不需要高驰连接。"""
        try:
            return JSONResponse(storage.list_manual(offset, limit), headers=PRIVATE_HEADERS)
        except (pymysql.Error, ValueError, ZoneInfoNotFoundError) as error:
            return _failure(request, error)

    @router.get("/manual/{activity_id}")
    def manual_detail(activity_id: ManualId, request: Request):
        """列表按活动编号读取编辑所需的最新手动详情。"""
        try:
            return JSONResponse(storage.read_manual(activity_id), headers=PRIVATE_HEADERS)
        except (pymysql.Error, ValueError) as error:
            return _failure(request, error)

    @router.put("/manual/{activity_id}")
    async def save_manual(activity_id: ManualId, request: Request):
        """按活动编号新增或更新手工课，等待事务提交后才返回成功。"""
        try:
            key = write_key(request)
            form = await _form(request, ManualForm)
            result = await run_in_threadpool(storage.save_manual, activity_id, form, key, request.state.request_id)
            return JSONResponse(result, headers=PRIVATE_HEADERS)
        except (pymysql.Error, ValueError, ZoneInfoNotFoundError) as error:
            return _failure(request, error)

    @router.delete("/manual/{activity_id}")
    def delete_manual(activity_id: ManualId, request: Request, version: int = Query(ge=1, le=SAFE_INTEGER)):
        """按用户确认的版本删除手工课，历史记录仍可追溯。"""
        try:
            result = storage.delete_manual(activity_id, version, write_key(request), request.state.request_id)
            return JSONResponse(result, headers=PRIVATE_HEADERS)
        except (pymysql.Error, ValueError) as error:
            return _failure(request, error)

    @router.get("/coros/{activity_id}")
    def supplement(activity_id: CorosId, request: Request):
        """返回本机高驰活动的可信分圈，以及当前仍适用的补充内容。"""
        try:
            return JSONResponse(storage.get_supplement(activity_id), headers=PRIVATE_HEADERS)
        except (pymysql.Error, ValueError) as error:
            return _failure(request, error)

    @router.put("/coros/{activity_id}")
    async def save_supplement(activity_id: CorosId, request: Request):
        """核对补充表单和活动版本，保存独立详情并返回正式版本。"""
        try:
            key = write_key(request)
            form = await _form(request, SupplementForm)
            result = await run_in_threadpool(storage.save_supplement, activity_id, form, key, request.state.request_id)
            return JSONResponse(result, headers=PRIVATE_HEADERS)
        except (pymysql.Error, ValueError) as error:
            return _failure(request, error)

    return router
