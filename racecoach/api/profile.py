"""本机运动员档案接口。只接受约定的栏目，不允许直接写账号、时区和安全字段。"""

from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

import pymysql
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from racecoach.api.forms import form_body, write_key
from racecoach.api.http_support import PRIVATE_HEADERS, problem
from racecoach.domain.intake import IntakeError
from racecoach.domain.profile import ProfileUpdate
from racecoach.storage.profile import read_profile, save_profile


def profile_router(path: Path) -> APIRouter:
    """沿用训练表单的同源检查、请求大小限制、提交编号和错误格式。"""
    router = APIRouter(prefix="/api/v1")

    @router.get("/profile")
    def get_profile(request: Request):
        """返回编辑所需的档案和汇总，关闭浏览器缓存。"""
        try:
            return JSONResponse(read_profile(path), headers=PRIVATE_HEADERS)
        except (pymysql.Error, ValueError, ZoneInfoNotFoundError):
            return problem(request, 503, "profile_unavailable", "暂时无法读取运动员档案，请稍后重试。")

    @router.put("/profile")
    async def put_profile(request: Request):
        """提交档案栏目或一条成绩。冲突时保留原档案，客户端重新读取后再操作。"""
        try:
            key = write_key(request)
            try:
                form = ProfileUpdate.model_validate_json(await form_body(request))
            except ValidationError as error:
                # 不回显用户提交的原始值。数据库中旧档案的读取异常由外层单独处理。
                first = error.errors(include_input=False, include_context=False)[0]
                detail = (first["msg"].removeprefix("Value error, ") if first["type"] == "value_error"
                          else "档案格式或数值无效，请检查后再保存。")
                return problem(request, 422, "invalid_profile", detail)
            result = await run_in_threadpool(save_profile, path, form, key, request.state.request_id)
            return JSONResponse(result, headers=PRIVATE_HEADERS)
        except IntakeError as error:
            code = "invalid_profile" if error.code == "invalid_training" else error.code
            return problem(request, error.status, code, str(error))
        except (pymysql.Error, ValueError, ZoneInfoNotFoundError):
            return problem(request, 503, "profile_unavailable", "暂时无法确认保存结果，请重试本次提交。")

    return router
