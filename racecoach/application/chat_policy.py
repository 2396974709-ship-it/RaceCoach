"""为用户即将确认的模型请求生成说明和校验值。密钥不进入页面、任务或日志。"""

import hmac

from racecoach.adapters.chat_model import DeepSeekChatModel
from racecoach.domain.session_analysis import needs_heart_rate
from racecoach.storage.sync_jobs import digest


def permission(model, purpose: str, question: str = "") -> dict:
    """按实际接收方、用途和字段生成稳定标识。发送范围改变时同步更新版本。"""
    if not model:
        return {"recipient": "仅本机检索", "fields": "", "policy": None}
    cloud = isinstance(model, DeepSeekChatModel)
    address = getattr(model, "url", "")
    service = "DeepSeek 云端" if cloud else "本机模型"
    fields = "问题原文、本地日期、获准资料和本对话获准的未摘要问答和早期摘要（必要时发送旧问答整理摘要，含已选课日期，不含历史训练明细）"
    if purpose == "analysis":
        fields = "问题原文、所选课的类型、距离、用时、负荷、分圈、动作、记录版本及获准引用的资料"
        if needs_heart_rate(question):
            fields += "、心率"
    elif purpose == "clarification":
        fields += "、本次补充说明"
    policy = digest([1, service, address, model.name, purpose, fields])
    if cloud:
        # 即使云端接口和模型同名，改用另一个账号的密钥也要重新确认。
        policy = hmac.digest(model.api_key.encode(), policy.encode(), "sha256").hex()
    return {"recipient": f"{service} · {model.name}", "fields": fields, "policy": policy}
