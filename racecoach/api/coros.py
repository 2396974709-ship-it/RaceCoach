"""提供高驰授权、同步及本机数据查询接口。"""

import pymysql
import zlib
from datetime import date, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx2 as httpx
from fastapi import APIRouter, BackgroundTasks, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from racecoach.adapters.coros_mcp import CorosError
from racecoach.api.http_support import PRIVATE_HEADERS, problem, same_origin, submission_key
from racecoach.application.coros_auth import CONNECT_TIMEOUT, CorosConnection
from racecoach.application.coros_sync import CorosSync
from racecoach.domain.coros_data import ActivityKind
from racecoach.storage.coros import read_connection
from racecoach.storage.sync_jobs import SyncStateError, now_utc

COOKIE = "racecoach_coros_oauth"
CALLBACK = "/api/v1/coros/callback"
CONNECT_NOTICES = {
    "cancelled": "本次授权未完成。",
    "expired": "授权已超时，请重新连接。",
    "invalid": "无法核对本次授权，请重新连接。",
    "failed": "未能读取高驰资料或保存连接，请重试。",
    "unavailable": "高驰授权服务未返回有效的授权信息，请稍后重试。",
    "direct_error": "无法直连高驰授权服务。请检查网络，若需代理，请用 serve --coros-proxy 重启。",
    "proxy_error": "使用本机代理配置时无法连接高驰。请检查代理，或用 serve --coros-direct 重启。",
}


class ConnectRequest(BaseModel):
    """限制发起授权时可使用的账号地区选项。"""
    region: Literal["cn", "eu", "us", "auto"]


class SyncRequest(BaseModel):
    """描述同步的起止日期。不填日期时通常增量同步，backfill 为真则补查近十二周。"""
    start_date: date | None = None
    end_date: date | None = None
    backfill: bool = False


def coros_router(db_path: Path, *, direct: bool) -> APIRouter:
    """列出高驰接口的地址和处理函数，交给本机服务使用。"""
    # /connect 等地址统一加上这个开头。通用任务查询由问答和同步共用。
    router = APIRouter(prefix="/api/v1/coros")
    connection = CorosConnection(db_path, direct=direct)
    sync = CorosSync(db_path, connection, direct=direct)

    @router.post("/connect")
    async def start(request: Request):
        """收到页面选的地区后准备高驰授权，让浏览器前往高驰登录。"""
        # 只有 RaceCoach 自己的页面可以发起这项操作。
        if not same_origin(request):
            return problem(request, 403, "invalid_origin", "请从 RaceCoach 本地页面连接高驰。")
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        browser_form = content_type == "application/x-www-form-urlencoded"
        body = await request.body()
        try:
            if browser_form:
                fields = parse_qs(body.decode("utf-8"), max_num_fields=1)
                (region,) = fields.get("region", [])
                form = ConnectRequest(region=region)
            else:
                form = ConnectRequest.model_validate_json(body)
        except ValueError:
            if browser_form:
                return RedirectResponse("/?coros=invalid", status_code=303, headers=PRIVATE_HEADERS)
            return problem(request, 422, "invalid_region", "请选择有效的高驰账号地区。")
        try:
            # 通过 callback 的登记名称得到完整网址。高驰会让浏览器带授权结果访问它。
            pending = await run_in_threadpool(connection.start, form.region, str(request.url_for("coros_callback")))
        except (httpx.NetworkError, httpx.ProxyError, httpx.TimeoutException):
            # 登录前的连接错误无法判断账号地区。只传固定提示，不把异常中的网址回显到浏览器。
            notice = "direct_error" if direct else "proxy_error"
            if browser_form:
                return RedirectResponse(f"/?coros={notice}", status_code=303, headers=PRIVATE_HEADERS)
            return problem(request, 503, "coros_unavailable", CONNECT_NOTICES[notice])
        except CorosError as error:
            if browser_form:
                return RedirectResponse("/?coros=unavailable", status_code=303, headers=PRIVATE_HEADERS)
            return problem(request, 503, "coros_unavailable", str(error))
        except (httpx.HTTPError, ValueError, TypeError):
            if browser_form:
                return RedirectResponse("/?coros=unavailable", status_code=303, headers=PRIVATE_HEADERS)
            return problem(request, 503, "coros_unavailable", CONNECT_NOTICES["unavailable"])
        # 原生表单直接跳转，现有 JSON 调用仍返回授权地址。
        if browser_form:
            response = RedirectResponse(pending.authorization.url, status_code=303, headers=PRIVATE_HEADERS)
        else:
            response = JSONResponse({"authorization_url": pending.authorization.url}, headers=PRIVATE_HEADERS)
        # 高驰顶层导航回跳必须能携带这条短期 Cookie。它只用于核对本次浏览器。
        response.set_cookie(COOKIE, pending.browser_key, max_age=CONNECT_TIMEOUT, path=CALLBACK,
                            httponly=True, samesite="lax")
        return response

    @router.get("/callback", name="coros_callback")
    def callback(request: Request):
        """接收高驰返回的一次性授权结果，交给授权模块校验，最后跳回首页。"""
        state, codes, errors = [request.query_params.getlist(name) for name in ("state", "code", "error")]
        if len(state) != 1 or len(codes) > 1 or len(errors) > 1:
            outcome = "invalid"
        else:
            try:
                outcome = connection.complete(
                    state[0], request.cookies.get(COOKIE, ""), codes[0] if codes else "", errors[0] if errors else "",
                )
            except (CorosError, httpx.HTTPError, OSError, ValueError, TypeError, pymysql.Error):
                outcome = "failed"
        # 返回干净的页面地址，前端只接收结果标记。
        response = RedirectResponse(f"/?coros={outcome}", status_code=303, headers=PRIVATE_HEADERS)
        if outcome != "invalid":
            response.delete_cookie(COOKIE, path=CALLBACK)
        return response

    @router.get("/connection")
    def status(request: Request):
        """查看本机是否存过高驰绑定及对应的令牌，给页面返回连接状态。"""
        try:
            return JSONResponse(connection.status(), headers=PRIVATE_HEADERS)
        except (pymysql.Error, OSError, ValueError, zlib.error):
            return problem(request, 503, "connection_unavailable", "无法读取本地高驰连接。")

    @router.post("/sync", status_code=202)
    def start_sync(form: SyncRequest, request: Request, tasks: BackgroundTasks):
        """核对来源、提交编号和日期。登记后台同步后先返回任务编号和 HTTP 202。"""
        if not same_origin(request):
            return problem(request, 403, "invalid_origin", "请从本机 RaceCoach 发起同步。")
        key = submission_key(request)
        if key is None:
            return problem(request, 422, "invalid_idempotency_key", "请提供本次同步请求的编号（Idempotency-Key）。")
        try:
            # application/coros_sync.py 决定查哪几天，然后登记任务。
            job_id = sync.enqueue(key, request.state.request_id, form.start_date, form.end_date, backfill=form.backfill)
        except SyncStateError as error:
            code = 422 if error.code == "invalid_sync_range" else 409
            return problem(request, code, error.code, str(error))
        except pymysql.Error:
            return problem(request, 503, "coros_storage_error", "目前无法读取或保存同步任务。")
        # 响应发出后执行同步。202 表示任务已接收，页面可以用编号查进度。
        tasks.add_task(sync.run, job_id)
        return JSONResponse({"job_id": job_id}, status_code=202, headers=PRIVATE_HEADERS)

    @router.get("/fitness")
    def fitness(request: Request):
        """！读本机保存的。返回当前高驰连接最近保存的体能与训练负荷数据。"""
        try:
            bound = read_connection(db_path)
            if not bound:
                return problem(request, 409, "coros_not_connected", "请先连接高驰账号。")
            return JSONResponse(sync.storage.latest_snapshots(bound["account_ref"]), headers=PRIVATE_HEADERS)
        except (pymysql.Error, ValueError):
            return problem(request, 503, "coros_storage_error", "无法读取本地高驰快照。")

    @router.get("/activities")
    def activities(
        request: Request,
        offset: int = Query(0, ge=0, le=1_000_000_000),
        limit: int = Query(50, ge=1, le=50),
        kind: ActivityKind | None = None,
        days: int | None = Query(None, ge=1, le=366),
        by_day: bool = False,
    ):
        """读取当前连接的本机活动。by_day 开启时偏移和页大小按有记录的日期计算。"""
        try:
            bound = read_connection(db_path)
            if not bound:
                return problem(request, 409, "coros_not_connected", "请先连接高驰账号。")
            # 与同步统一使用档案时区。近 7 天包括今天和前 6 天。
            today = now_utc().astimezone(ZoneInfo(bound["timezone"])).date() if days else None
            start = today - timedelta(days=days - 1) if today and days else None
            page = sync.storage.list_activities(
                bound["account_ref"], offset, limit, kind=kind, start_date=start, end_date=today, by_day=by_day,
            )
            return JSONResponse(page, headers=PRIVATE_HEADERS)
        except (pymysql.Error, ValueError, ZoneInfoNotFoundError):
            return problem(request, 503, "coros_storage_error", "无法读取本地高驰活动。")

    return router
