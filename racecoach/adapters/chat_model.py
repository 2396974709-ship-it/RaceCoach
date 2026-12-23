"""连接 DeepSeek 或本机模型，读取完整的 JSON 回答。"""

import asyncio
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx2 as httpx

MAX_CALL_SECONDS = 25
OUTPUT_TOKENS = 6000
SUMMARY_TOKENS = 800
ANSWER_TOKENS = 2000
MAX_MODEL_BYTES = 128 * 1024
DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"
# 官方 V4.1 Flash 使用滚动别名，具体快照由服务端决定。
DEEPSEEK_MODEL = "deepseek-flash"
DEEPSEEK_ENV_PATH = Path(__file__).resolve().parents[2] / ".env"


def output_limit(data: dict) -> int:
    """按后端组装的请求结构分配输出额度。普通回答、摘要单独限长，分析与复核沿用原额度。"""
    if "previous_summary" in data:
        return SUMMARY_TOKENS
    if "evidence" in data and "claims" not in data and "facts" not in data:
        return ANSWER_TOKENS
    return OUTPUT_TOKENS


class ChatModelError(RuntimeError):
    """模型配置、连接或返回格式有误，不能继续发布模型回答。"""

    def __init__(self, message: str, *, help_text: str | None = None):
        """保存内部错误和可展示的固定提示。提示不能包含密钥或供应商响应正文。"""
        super().__init__(message)
        self.help_text = help_text


class InvalidModelOutput(ChatModelError):
    """回复截断或结构有误。可在问答预算内重试，网络、权限或安全拒绝不属于此类。"""

    def __init__(self, message: str, code: str = "invalid_format"):
        """code 只记录固定的错误分类，不记录供应商返回的内容。"""
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ChatModel:
    """共用 Chat Completions 的调用时间、响应大小和结果校验。"""

    url: str
    name: str

    def complete(self, instruction: str, data: dict, remaining_seconds: float) -> dict:
        """在后台线程中等待完整结果，超时时抛出可识别的模型错误。"""
        try:
            return asyncio.run(self._request(instruction, data, min(remaining_seconds, MAX_CALL_SECONDS)))
        except httpx.HTTPStatusError as error:
            raise self._http_failure(error.response.status_code) from None
        except (TimeoutError, httpx.TimeoutException):
            raise ChatModelError("模型请求超时。", help_text="本次模型请求超时，请稍后重试。") from None
        except httpx.RequestError:
            raise ChatModelError("模型连接失败。", help_text="暂时无法连接模型服务，请检查网络后重试。") from None
        except (ValueError, KeyError, IndexError, TypeError, RecursionError):
            raise InvalidModelOutput("模型未返回有效结果。", "invalid_response") from None

    def _request_options(self) -> tuple[dict, dict[str, str]]:
        """返回供应商额外参数和请求头，本机模型默认无需密钥。"""
        return {}, {}

    def _http_failure(self, status: int) -> ChatModelError:
        """将供应商拒绝转换为固定错误，不使用上游正文。"""
        return ChatModelError(f"模型接口返回 HTTP {status}。")

    async def _request(self, instruction: str, data: dict, seconds: float) -> dict:
        """整次调用共用一个时限，只接受一份完整的 JSON 对象。"""
        options, headers = self._request_options()
        payload = {**options, "max_tokens": output_limit(data), "model": self.name, "stream": False, "response_format": {"type": "json_object"},
                   "messages": [{"role": "system", "content": instruction},
                                {"role": "user", "content": json.dumps(data, ensure_ascii=False)}]}
        # 保持指定目的地，拒绝重定向。DeepSeek 密钥只随发往官方 HTTPS 接口的请求发送。
        async with asyncio.timeout(seconds), httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
            async with client.stream("POST", self.url, json=payload, headers=headers, timeout=seconds) as response:
                response.raise_for_status()
                content = bytearray()
                async for block in response.aiter_bytes():
                    if len(content) + len(block) > MAX_MODEL_BYTES:
                        raise ChatModelError("模型返回过长。")
                    content.extend(block)
        choice = json.loads(content)["choices"][0]
        message = choice["message"]
        if (not isinstance(message, dict) or message.get("tool_calls")
                or message.get("function_call") or message.get("refusal")):
            raise ChatModelError("模型回答未完整结束。")
        if choice["finish_reason"] == "length":
            # 截断的 JSON 可能缺少后续限制条件，不能拼接或发布其中的半句话。
            raise InvalidModelOutput("模型回答未完整结束。", "truncated")
        if choice["finish_reason"] != "stop":
            raise ChatModelError("模型回答未完整结束。")
        text = message.get("content")
        if not isinstance(text, str) or not text.strip():
            raise InvalidModelOutput("模型未返回正文。", "empty_content")
        # 只去掉包住整份 JSON 的 Markdown 标记，不截取局部对象或猜测缺失的引号。
        text = text.strip().removeprefix("\ufeff").strip()
        first, _, body = text.partition("\n")
        if first.strip().lower() in ("```json", "```") and body.endswith("```"):
            text = body[:-3].strip()
        try:
            result = json.loads(text)
        except json.JSONDecodeError:
            raise InvalidModelOutput("模型未返回有效结果。", "invalid_json") from None
        if not isinstance(result, dict):
            raise InvalidModelOutput("模型返回格式无效。")
        return result


class LocalChatModel(ChatModel):
    """连接用户明确配置的本机模型。"""

    @classmethod
    def from_environment(cls) -> "LocalChatModel | None":
        """读取可选配置，本机模型地址只接受回环 IP。"""
        url = os.getenv("RACECOACH_CHAT_MODEL_URL", "").strip()
        name = os.getenv("RACECOACH_CHAT_MODEL_NAME", "").strip()
        if not url and not name:
            return None
        try:
            parts = urlsplit(url)
            local = (parts.scheme in {"http", "https"} and parts.hostname in {"127.0.0.1", "::1"}
                     and parts.port is not None and parts.username is None and parts.password is None
                     and parts.path.endswith("/chat/completions") and not parts.query and not parts.fragment)
        except ValueError:
            local = False
        if not local or not name or len(name) > 160 or any(ord(char) < 32 for char in name):
            raise ChatModelError("本机模型地址或名称无效。", help_text="请检查本机模型地址和名称。")
        return cls(url, name)


@dataclass(frozen=True)
class DeepSeekChatModel(ChatModel):
    """使用 RaceCoach 本机配置里的密钥请求 DeepSeek 官方云端模型。"""

    url: str = field(default=DEEPSEEK_URL, init=False)
    name: str = field(default=DEEPSEEK_MODEL, init=False)
    api_key: str = field(repr=False)

    def _request_options(self) -> tuple[dict, dict[str, str]]:
        """按官方接口设置认证和非思考模式。三次问答调用各自返回完整 JSON。"""
        return {"thinking": {"type": "disabled"}}, {"Authorization": f"Bearer {self.api_key}"}

    def _http_failure(self, status: int) -> ChatModelError:
        """用可操作的本地文案区分密钥无效、余额和限流。"""
        message = {
            401: "DeepSeek 未接受 API Key，请检查 项目根目录下的 .env 中的密钥。",
            402: "DeepSeek 账户余额不足，请在 DeepSeek 平台查看余额。",
            429: "DeepSeek 请求频率达到上限，请稍后重试。",
            503: "DeepSeek 服务繁忙，请稍后重试。",
        }.get(status, "DeepSeek 暂时无法完成本次请求，请稍后重试。")
        return ChatModelError(f"DeepSeek 接口返回 HTTP {status}。", help_text=message)


def configured_chat_model() -> ChatModel | None:
    """每次问答重读项目密钥。填好后直接提新问题，空白时沿用本机配置或本地搜索。"""
    key = _read_deepseek_key(DEEPSEEK_ENV_PATH)
    return DeepSeekChatModel(key) if key else LocalChatModel.from_environment()


def _read_deepseek_key(path: Path) -> str:
    """只读取 DEEPSEEK_API_KEY 这一行。文件缺失或留空表示未配置。"""
    invalid = "请检查 项目根目录下的 .env，保留一行 DEEPSEEK_API_KEY=，等号后填写 API Key。"
    try:
        with path.open("rb") as file:
            content = file.read(8193)
        if len(content) > 8192:
            raise ValueError()
        lines = content.decode("utf-8-sig").splitlines()
    except FileNotFoundError:
        return ""
    except (OSError, ValueError):
        raise ChatModelError("无法读取 DeepSeek API Key 配置。", help_text=invalid) from None
    values = []
    for line in lines:
        name, separator, value = line.partition("=")
        if separator and name.strip() == "DEEPSEEK_API_KEY":
            values.append(value.strip())
    key = values[0] if values else ""
    if len(values) > 1 or len(key) > 1024 or any(not 33 <= ord(char) <= 126 or char in "'\"" for char in key):
        raise ChatModelError("DeepSeek API Key 格式不正确。", help_text=invalid)
    return key
