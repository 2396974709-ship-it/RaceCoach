"""由同一个本地服务提供页面、静态文件和 HTTP 接口。"""

import pymysql
from datetime import date
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfoNotFoundError

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from racecoach.api.coach_chat import chat_router
from racecoach.api.coros import CONNECT_NOTICES, coros_router
from racecoach.api.http_support import PRIVATE_HEADERS, problem
from racecoach.api.intake import intake_router
from racecoach.api.profile import profile_router
from racecoach.api.race_goals import race_goal_router
from racecoach.domain.intake import IntakeError
from racecoach.storage.database import SCHEMA_VERSION, connect, prepare_database, schema_version
from racecoach.storage.training_load import read_training_load

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"


def create_app(db_path: Path, *, coros_direct: bool = True) -> FastAPI:
    """组装本机页面与 API。高驰默认直连，传入 False 时读取系统代理配置。"""
    script = FRONTEND / "dist" / "main.js"
    if not script.is_file():
        raise RuntimeError("缺少前端编译文件。请在项目根目录运行 npm ci 和 npm run build。")
    script_version = sha256(script.read_bytes()).hexdigest()[:12]
    db_path = db_path.resolve()
    prepare_database(db_path)  #启动服务时进行建库检查

    app = FastAPI(title="RaceCoach", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.mount("/assets", StaticFiles(directory=FRONTEND / "dist"), name="assets")
    # 把高驰接口加入本机服务。例如收到 POST /api/v1/coros/connect 时执行 start()。
    app.include_router(coros_router(db_path, direct=coros_direct))
    app.include_router(intake_router(db_path))
    app.include_router(profile_router(db_path))
    app.include_router(race_goal_router(db_path))
    app.include_router(chat_router(db_path))

    @app.middleware("http")
    async def add_request_id(request: Request, call_next):
        """为本次请求生成编号，供接口错误、响应头和故障排查使用。"""
        request.state.request_id = uuid4().hex
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        return response

    @app.get("/")
    def home(request: Request):
        """返回首页，并带上授权结果提示和前端脚本版本。"""
        page = (FRONTEND / "index.html").read_text(encoding="utf-8")
        notice = CONNECT_NOTICES.get(request.query_params.get("coros", ""), "")
        page = page.replace("{{coros_notice}}", notice).replace("{{script_version}}", script_version)
        return HTMLResponse(page, headers={"Cache-Control": "no-store"})

    @app.get("/styles.css")
    def stylesheet():
        """提供首页使用的本地样式表。"""
        return FileResponse(FRONTEND / "styles.css")

    @app.get("/api/v1/dashboard")
    def dashboard(request: Request, period_start: date | None = None, period_end: date | None = None):
        """读取训练负荷。日期按当地日历，省略日期则使用本周。"""
        try:
            report = read_training_load(db_path, period_start, period_end)
            return JSONResponse(report, headers=PRIVATE_HEADERS)
        except IntakeError as error:
            return problem(request, error.status, error.code, str(error))
        except (pymysql.Error, ValueError, ZoneInfoNotFoundError, OverflowError):
            return problem(request, 503, "training_storage_unavailable", "暂时无法读取训练负荷，请稍后重试。")

    @app.get("/api/v1/health")
    def health(request: Request) -> JSONResponse:
        """回答本机服务能否读当前数据库，以及数据库版本是否正确。检查失败返回 503。"""
        try:
            with connect(db_path) as db:
                version = schema_version(db)
                db.execute("SELECT id FROM profile LIMIT 1").fetchone()
            if version != SCHEMA_VERSION:
                raise pymysql.DatabaseError("Unexpected schema version")
        except pymysql.Error:
            return JSONResponse(
                status_code=503,
                media_type="application/problem+json",
                headers={"Cache-Control": "no-store"},
                content={
                    "type": "about:blank",
                    "title": "数据库不可用",
                    "status": 503,
                    "detail": "请检查数据库配置后重启 RaceCoach。",
                    "instance": request.url.path,
                    "code": "database_unavailable",
                    "request_id": request.state.request_id,
                },
            )
        return JSONResponse(
            {"status": "ok", "schema_version": version},
            headers={"Cache-Control": "no-store"},
        )

    return app
