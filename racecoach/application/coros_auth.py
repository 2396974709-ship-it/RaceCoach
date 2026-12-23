"""管理一次高驰授权，并把新连接和账号资料一起保存。"""

import logging
import secrets
import pymysql
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

from racecoach.adapters.coros_mcp import (
    Authorization, exchange_code, oauth_config, open_client, read_account_profile, start_authorization,
)
from racecoach.adapters.windows_credentials import WindowsCredentialStore
from racecoach.storage.coros import read_connection, save_connection

CONNECT_TIMEOUT = 300
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PendingConnection:
    """保存一次尚未完成的授权，包含浏览器校验值和有效期限。"""
    authorization: Authorization
    browser_key: str
    expires_at: float


class CorosConnection:
    """管理本地授权流程、当前绑定和 Windows 凭据的更新。"""
    def __init__(self, db_path: Path, *, direct: bool):
        """准备数据库和凭据存储，并用同一把锁协调授权与续期。"""
        self.db_path = db_path
        self.direct = direct
        self.credentials = WindowsCredentialStore()
        self.pending: PendingConnection | None = None
        self.lock = Lock()

    def start(self, region: str, redirect_uri: str) -> PendingConnection:
        """用地区和本机返回地址生成高驰登录网址，等待浏览器带授权结果回来。"""
        with self.lock, open_client(direct=self.direct) as client:
            # 这两个函数由 adapters/coros_mcp.py 提供。先查高驰地址，再登记本机返回地址。
            config = oauth_config(client, region)
            authorization = start_authorization(client, config, redirect_uri, name="RaceCoach", persistent=True)
            # 授权待办记在内存里，5 分钟后过期。另生成一个给浏览器的校验值。
            self.pending = PendingConnection(authorization, secrets.token_urlsafe(32), time.monotonic() + CONNECT_TIMEOUT)
            return self.pending

    def complete(self, state: str, browser_key: str, code: str, error: str) -> str:
        """核对回调是否属于本次浏览器，再换令牌、读账号资料并保存。"""
        with self.lock:
            pending = self.pending
            if pending is None or time.monotonic() >= pending.expires_at:
                self.pending = None
                return "expired"
            if not (
                secrets.compare_digest(state.encode(), pending.authorization.state.encode())
                and secrets.compare_digest(browser_key.encode(), pending.browser_key.encode())
            ):
                return "invalid"
            # 只有发起授权的浏览器可用一次回调。重复访问不会再次换令牌。
            self.pending = None
            if error or not code:
                return "cancelled"
            with open_client(direct=self.direct) as client:
                tokens = exchange_code(client, pending.authorization, code, persistent=True) #换取令牌
                profile = read_account_profile(client, tokens)     #读取这个账号的基础资料

            self._save(tokens, profile)
            return "connected"

    def status(self) -> dict:
        """根据本机绑定与凭据是否存在，返回已连接、未连接或需要重连。"""
        connection = read_connection(self.db_path)
        if connection is None:
            return {"status": "disconnected"}
        if self.credentials.read(connection["credential_ref"]) is None:
            return {"status": "reconnect"}
        return {
            "status": "connected",
            "connected_at": connection["connected_at"],
            "issuer": connection["issuer"],
        }

    def _save(self, tokens: dict, profile: dict) -> None:
        # MCP 的公开资料接口未保证返回稳定的账号编号。每次新授权单独标记来源。
        """先保存新凭据，再更换数据库绑定。由两步的结果决定清理哪条凭据。"""
        account_ref = secrets.token_hex(16)
        ref = f"RaceCoach/COROS/{account_ref}"
        snapshot = {
            "account_ref": account_ref,
            "issuer": tokens["issuer"],
            "fetched_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "data": profile,
        }
        self.credentials.save(ref, tokens)
        try:
            prior = save_connection(self.db_path, account_ref, ref, snapshot)
        except (pymysql.Error, ValueError, TypeError):
            # 写库失败时只清理新凭据，原连接仍可使用。
            self._delete_credential(ref)
            raise
        if prior:
            self._delete_credential(prior)

    def _delete_credential(self, ref: str) -> None:
        """尽力清理指定凭据，清理失败时记录简短日志，由主流程保留原结果。"""
        try:
            self.credentials.delete(ref)
        except OSError:
            logger.warning("未能清理一条高驰凭据。")
