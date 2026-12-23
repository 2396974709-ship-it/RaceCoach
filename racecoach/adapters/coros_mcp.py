"""高驰 OAuth 与只读 MCP 请求。所有带令牌的请求都发送到已核对的高驰站点。"""

import base64
import hashlib
import json
import secrets
import ssl
import time
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

import httpx2 as httpx
import truststore

GATEWAY = "https://mcp.coros.com"
REGIONS = {"cn": "https://mcpcn.coros.com", "eu": "https://mcpeu.coros.com", "us": "https://mcpus.coros.com"}
PROTOCOL = "2025-06-18"


class CorosError(RuntimeError):
    """可以安全展示的高驰连接错误。"""


class CorosAuthorizationExpired(CorosError):
    """高驰不再接受本机保存的授权。"""


@dataclass(frozen=True)
class Authorization:
    """保存本次授权的高驰配置、一次性校验信息和浏览器跳转地址。"""
    config: dict
    redirect_uri: str
    client_id: str
    state: str
    verifier: str
    url: str


def open_client(*, direct: bool = False) -> httpx.Client:
    """创建使用系统证书的高驰 HTTP 客户端。direct 为真时跳过环境代理。"""
    tls = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    return httpx.Client(verify=tls, timeout=15, follow_redirects=False, trust_env=not direct)


def oauth_config(client: httpx.Client, region: str) -> dict:
    """读取指定地区的授权配置，并核对签发方、接口地址和校验方式。"""
    base = REGIONS.get(region, GATEWAY)
    response = client.get(f"{base}/.well-known/oauth-authorization-server")
    response.raise_for_status()
    config = response.json()
    if not isinstance(config, dict):
        raise CorosError("高驰返回了无效的授权配置。")
    issuer = config.get("issuer")
    if issuer not in REGIONS.values() or (region != "auto" and issuer != base):
        raise CorosError("高驰返回了与所选账号地区不符的授权地址。")
    for key in ("registration_endpoint", "authorization_endpoint", "token_endpoint"):
        endpoint = config.get(key)
        if not isinstance(endpoint, str):
            raise CorosError("高驰授权配置缺少必要的地址。")
        parsed = urlsplit(endpoint)
        # 登记、登录和换令牌都应留在核对过的高驰地区地址，避免把凭据发到其他站点。
        if f"{parsed.scheme}://{parsed.netloc}" != issuer or parsed.query or parsed.fragment:
            raise CorosError("高驰授权配置包含不同来源的地址。")
    if "S256" not in (config.get("code_challenge_methods_supported") or []):
        raise CorosError("高驰授权服务未声明支持 S256 校验。")
    return config


def start_authorization(client, config: dict, redirect_uri: str, *, name: str, persistent: bool) -> Authorization:
    """向高驰登记本机回调地址，生成本次授权的跳转地址与一次性校验信息。"""
    scope = "openid offline_access mcp.tools" if persistent else "openid mcp.tools"
    grants = ["authorization_code", "refresh_token"] if persistent else ["authorization_code"]
    registration = client.post(config["registration_endpoint"], json={
        "client_name": name,
        "redirect_uris": [redirect_uri],
        "grant_types": grants,
        "response_types": ["code"],
        "scope": scope,
        "token_endpoint_auth_method": "none",
    })
    registration.raise_for_status()
    registered = registration.json()
    client_id = registered.get("client_id") if isinstance(registered, dict) else None
    if not isinstance(client_id, str) or not client_id:
        raise CorosError("高驰未返回测试或应用的客户端编号。")

    # 高驰收到校验值，原始校验串留在后端，换令牌时才使用。
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    url = config["authorization_endpoint"] + "?" + urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": scope,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": f"{config['issuer']}/mcp",
        "state": state,
    })
    return Authorization(config, redirect_uri, client_id, state, verifier, url)


def exchange_code(client, authorization: Authorization, code: str, *, persistent: bool) -> dict:
    """用一次性授权码和原始校验串换取令牌，再统一返回字段。"""
    response = client.post(authorization.config["token_endpoint"], data={
        "grant_type": "authorization_code",
        "client_id": authorization.client_id,
        "redirect_uri": authorization.redirect_uri,
        "code": code,
        "code_verifier": authorization.verifier,
    })
    response.raise_for_status()
    return token_data(response.json(), authorization.client_id, authorization.config["issuer"], persistent)


def token_data(data: object, client_id: str, issuer: str, persistent: bool) -> dict:
    """校验令牌并整理为本地格式。长期连接必须有刷新令牌，过期时间保存为秒。"""
    if not isinstance(data, dict):
        raise CorosError("高驰返回了无效的令牌数据。")
    access = data.get("access_token")
    refresh = data.get("refresh_token")
    if not isinstance(access, str) or not access or str(data.get("token_type", "Bearer")).lower() != "bearer":
        raise CorosError("高驰未返回可使用的访问令牌。")
    if persistent and (not isinstance(refresh, str) or not refresh):
        raise CorosError("高驰未返回用于后续连接的刷新令牌。")
    expires_in = data.get("expires_in")
    return {
        "access_token": access,
        "refresh_token": refresh,
        "expires_at": int(time.time()) + int(expires_in) if expires_in is not None else None,
        "client_id": client_id,
        "issuer": issuer,
    }


def refresh_tokens(client, tokens: dict) -> dict:
    """向原签发地区续期。高驰明确拒绝旧凭据时，返回需要重新授权的错误。"""
    issuer = tokens.get("issuer")
    if issuer not in REGIONS.values() or not tokens.get("client_id") or not tokens.get("refresh_token"):
        raise CorosAuthorizationExpired("授权凭据不完整。请重新连接高驰。")
    response = client.post(f"{issuer}/oauth2/token", data={
        "grant_type": "refresh_token", "client_id": tokens["client_id"],
        "refresh_token": tokens["refresh_token"],
    })
    if response.status_code in (401, 403):
        raise CorosAuthorizationExpired("高驰授权已失效。请重新连接高驰。")
    if response.status_code == 400:
        try:
            error = response.json()
        except ValueError:
            error = None
        if isinstance(error, dict) and error.get("error") in {"invalid_grant", "invalid_client", "invalid_token"}:
            raise CorosAuthorizationExpired("高驰授权已失效。请重新连接高驰。")
    response.raise_for_status()
    return token_data(response.json(), tokens["client_id"], issuer, True)


def call_mcp(client, url, token, number, method, params, protocol=None):
    """发送一个高驰查询，兼容普通 JSON 和事件流，并核对响应编号后返回结果。"""
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
    if protocol:
        headers["MCP-Protocol-Version"] = protocol
    with client.stream("POST", url, headers=headers, json={
        "jsonrpc": "2.0", "id": number, "method": method, "params": params,
    }) as response:
        response.raise_for_status()
        if response.headers.get("content-type", "").startswith("text/event-stream"):
            # 一个事件可以有多行 data，并以空行收尾。只取请求编号匹配的事件。
            lines = []
            for line in response.iter_lines():
                if line.startswith("data:"):
                    lines.append(line[5:].lstrip())
                elif not line and lines:
                    payload = json.loads("\n".join(lines))
                    if isinstance(payload, dict) and payload.get("id") == number:
                        break
                    lines.clear()
            else:
                raise CorosError("高驰没有返回本次 MCP 请求的结果。")
        else:
            response.read()
            payload = response.json()
    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, dict) or payload.get("id") != number or "error" in payload or result.get("isError"):
        # 只展示本机指定的工具名和协议错误码。远端原文可能包含账号或请求参数。
        tool = params["name"] if method == "tools/call" else method
        error = payload.get("error") if isinstance(payload, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        reason = "调用失败"
        if isinstance(error, dict) and "unknown tool" in str(error.get("message")).lower():
            reason = "工具不存在"
        elif not isinstance(payload, dict) or payload.get("id") != number:
            reason = "响应编号不匹配"
        suffix = f"（错误码 {code}）" if type(code) is int else ""
        raise CorosError(f"高驰 {tool} {reason}{suffix}。")
    return result


def initialize(client, tokens: dict) -> str:
    """和高驰协商接口版本，供接下来的数据查询使用。"""
    session = call_mcp(client, f"{tokens['issuer']}/mcp", tokens["access_token"], 1, "initialize", {
        "protocolVersion": PROTOCOL, "capabilities": {},
        "clientInfo": {"name": "RaceCoach", "version": "0.1"},
    })
    protocol = session.get("protocolVersion")
    return protocol if isinstance(protocol, str) else PROTOCOL


def read_account_profile(client, tokens: dict) -> dict:
    """查询授权账号的基础资料，保留高驰返回的结构或文本以供核对。"""
    protocol = initialize(client, tokens)
    result = call_mcp(client, f"{tokens['issuer']}/mcp", tokens["access_token"], 2, "tools/call", {
        "name": "queryUserInfo", "arguments": {},
    }, protocol)
    # 高驰可能返回结构化资料，也可能只返回文本。保留来源格式，供以后核对。
    data = result.get("structuredContent")
    if isinstance(data, dict):
        return {"structured": data}
    text = [block["text"] for block in (result.get("content") or [])
            if isinstance(block, dict) and block.get("type") == "text"
            and isinstance(block.get("text"), str) and block["text"].strip()]
    if text:
        return {"text": text}
    raise CorosError("高驰未返回可保存的账号基础资料。")
