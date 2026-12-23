"""本机业务接口共用的来源检查、提交编号和错误响应。"""

from fastapi import Request
from fastapi.responses import JSONResponse

PRIVATE_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def same_origin(request: Request) -> bool:
    """仅允许 RaceCoach 页面发起写入，避免第三方网页代替用户提交。"""
    return request.headers.get("origin") == str(request.base_url).rstrip("/")


def submission_key(request: Request) -> str | None:
    """取用户此次提交的编号。重试沿用同一个编号，缺失或超长时返回空值。"""
    key = request.headers.get("idempotency-key", "").strip()
    return key if 0 < len(key) <= 128 else None


def problem(request: Request, status: int, code: str, detail: str) -> JSONResponse:
    """按统一格式返回可读错误和请求编号，不曝光内部异常细节。"""
    return JSONResponse(
        {"type": "about:blank", "title": detail, "status": status, "detail": detail,
         "instance": request.url.path, "code": code, "request_id": request.state.request_id},
        status_code=status, media_type="application/problem+json", headers=PRIVATE_HEADERS,
    )
