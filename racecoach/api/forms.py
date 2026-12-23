"""比赛目标、运动员档案与训练录入共用的表单保护。业务字段由各自接口校验。"""

from fastapi import Request

from racecoach.api.http_support import same_origin, submission_key
from racecoach.domain.intake import IntakeError

MAX_BODY_BYTES = 262_144


def write_key(request: Request) -> str:
    """先核对本机页面来源，再取此次写入的提交编号。"""
    if not same_origin(request):
        raise IntakeError("请从本机 RaceCoach 页面提交表单。", "invalid_origin", 403)
    key = submission_key(request)
    if key is None:
        raise IntakeError("缺少有效的提交编号，请重新打开页面后再保存。", "invalid_idempotency_key")
    return key


async def form_body(request: Request) -> bytearray:
    """按实际收到的字节限制 JSON 大小，避免依赖可缺省的请求长度。"""
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise IntakeError("表单需要以 JSON 提交。", "invalid_content_type", 415)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY_BYTES:
            raise IntakeError("本次表单太大，请减少不必要的条目。", "training_body_too_large", 413)
        body.extend(chunk)
    return body
