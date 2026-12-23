"""用模拟高驰和测试专用的凭据存储检查完整授权流程。"""

import base64
import hashlib
import json
import pymysql
from urllib.parse import parse_qs, urlsplit

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient

from racecoach.api.app import create_app
from racecoach.application import coros_auth
from racecoach.storage.database import connect

BASE = "http://127.0.0.1:8765"
ISSUER = "https://mcpcn.coros.com"
COOKIE = "racecoach_coros_oauth"
ACCESS = "test-access-only"
REFRESH = "test-refresh-only"


class MemoryCredentials:
    """用内存字典代替 Windows 凭据库，方便检查测试中的凭据清理。"""
    def __init__(self):
        """为本次测试创建独立的凭据字典。"""
        self.records = {}

    def save(self, ref, tokens):
        """记录指定引用下的模拟令牌。"""
        self.records[ref] = tokens

    def read(self, ref):
        """按引用返回模拟令牌，缺失时返回 None。"""
        return self.records.get(ref)

    def delete(self, ref):
        """移除模拟凭据，允许测试重复清理。"""
        self.records.pop(ref, None)


class FakeCoros:
    """模拟高驰授权配置、登记、换令牌与读取账号资料。"""
    def __init__(self):
        """设置账号基础资料及本次校验串的初始状态。"""
        self.calls = []
        self.profile = {"structuredContent": {"height": 178}}
        self.challenge = ""

    def __call__(self, request):
        """按高驰接口地址返回固定响应，并核对请求的关键参数。"""
        path = request.url.path
        self.calls.append(path)
        assert request.url.host == "mcpcn.coros.com"
        if path == "/.well-known/oauth-authorization-server":
            body = {
                "issuer": ISSUER,
                "authorization_endpoint": ISSUER + "/oauth2/authorize",
                "registration_endpoint": ISSUER + "/connect/register",
                "token_endpoint": ISSUER + "/oauth2/token",
                "code_challenge_methods_supported": ["S256"],
            }
        elif path == "/connect/register":
            data = json.loads(request.content)
            assert data["redirect_uris"] == [BASE + "/api/v1/coros/callback"]
            assert "offline_access" in data["scope"]
            body = {"client_id": "client-id"}
        elif path == "/oauth2/token":
            form = parse_qs(request.content.decode())
            assert form["code"] == ["test-code"]
            digest = hashlib.sha256(form["code_verifier"][0].encode()).digest()
            assert self.challenge == base64.urlsafe_b64encode(digest).decode().rstrip("=")
            body = {"access_token": ACCESS, "refresh_token": REFRESH, "expires_in": 600}
        else:
            assert path == "/mcp" and request.headers["authorization"] == "Bearer " + ACCESS
            data = json.loads(request.content)
            if data["method"] == "initialize":
                body = {"id": 1, "result": {"protocolVersion": "2025-06-18"}}
            else:
                assert data["params"] == {"name": "queryUserInfo", "arguments": {}}
                body = {"id": 2, "result": self.profile}
        return httpx.Response(200, json=body)


@pytest.fixture
def coros_setup(monkeypatch, mysql_config):
    """为授权用例提供独立数据库路径、模拟网络和内存凭据。"""
    remote = FakeCoros()
    credentials = MemoryCredentials()
    monkeypatch.setattr(coros_auth, "WindowsCredentialStore", lambda: credentials)
    monkeypatch.setattr(coros_auth, "open_client", lambda **_: httpx.Client(transport=httpx.MockTransport(remote)))
    return mysql_config, remote, credentials


def begin(client, remote):
    """发起一次测试授权并提取回调时需要使用的 state。"""
    response = client.post("/api/v1/coros/connect", json={"region": "cn"}, headers={"Origin": BASE})
    assert response.status_code == 200
    assert "HttpOnly" in response.headers["set-cookie"] and "SameSite=lax" in response.headers["set-cookie"]
    authorize = urlsplit(response.json()["authorization_url"])
    args = parse_qs(authorize.query)
    assert authorize.hostname == "mcpcn.coros.com" and args["code_challenge_method"] == ["S256"]
    remote.challenge = args["code_challenge"][0]
    return args["state"][0]


def callback(client, state, **values):
    """向本机接口发送模拟的高驰回调，保留跳转响应供断言。"""
    return client.get("/api/v1/coros/callback", params={"state": state, **values}, follow_redirects=False)


def test_authorize_persists_connection_and_user_data(coros_setup):
    """验证授权后账号资料入库，连接及凭据在应用重建后仍可读取。"""
    path, remote, credentials = coros_setup
    with TestClient(create_app(path), base_url=BASE) as client:
        assert client.get("/api/v1/coros/connection").json() == {"status": "disconnected"}
        state = begin(client, remote)
        result = callback(client, state, code="test-code")
        assert result.status_code == 303 and result.headers["Location"] == "/?coros=connected"
        assert result.headers["Referrer-Policy"] == "no-referrer"
        assert client.get("/api/v1/coros/connection").json()["status"] == "connected"
    with connect(path) as db:
        ref, account = db.execute("SELECT credential_ref, account_ref FROM coros_connection").fetchone()
        saved = db.execute("SELECT coros_profile_json FROM profile").fetchone()[0]
        data = json.loads(saved)
        assert data["account_ref"] == account
        assert data["data"] == {"structured": {"height": 178}}
        assert ACCESS not in saved and REFRESH not in saved and "test-code" not in saved
        assert not db.execute("SELECT 1 FROM activity").fetchone()
        assert db.execute("SELECT @@foreign_key_checks").fetchone() == (1,)
    assert credentials.records[ref]["access_token"] == ACCESS
    assert credentials.records[ref]["refresh_token"] == REFRESH
    with TestClient(create_app(path), base_url=BASE) as client:
        assert client.get("/api/v1/coros/connection").json()["status"] == "connected"
        credentials.delete(ref)
        assert client.get("/api/v1/coros/connection").json() == {"status": "reconnect"}


def test_real_connect_button_works_as_a_form_without_javascript(coros_setup):
    """验证连接按钮可提交原生表单，并检查同源校验和官方跳转。"""
    path, remote, _ = coros_setup
    with TestClient(create_app(path), base_url=BASE) as client:
        home = client.get("/").text
        assert 'action="/api/v1/coros/connect" method="post"' in home
        assert 'id="connect-coros" type="submit">连接高驰</button>' in home
        assert '<script type="module" src="/assets/' in home

        endpoint = "/api/v1/coros/connect"
        denied = client.post(endpoint, data={"region": "cn"}, headers={"Origin": "https://example.com"})
        assert denied.status_code == 403 and not remote.calls
        invalid = client.post(endpoint, data={"region": "bad"}, headers={"Origin": BASE}, follow_redirects=False)
        assert invalid.status_code == 303 and invalid.headers["Location"] == "/?coros=invalid"
        assert "无法核对本次授权" in client.get(invalid.headers["Location"]).text

        browser = client.post(endpoint, data={"region": "cn"}, headers={"Origin": BASE}, follow_redirects=False)
        assert browser.status_code == 303
        authorization = urlsplit(browser.headers["Location"])
        assert authorization.hostname == "mcpcn.coros.com"
        fields = parse_qs(authorization.query)
        remote.challenge = fields["code_challenge"][0]
        assert callback(client, fields["state"][0], code="test-code").headers["Location"] == "/?coros=connected"


@pytest.mark.parametrize("options, expected_direct, notice", [
    ({}, True, "direct_error"),
    ({"coros_direct": False}, False, "proxy_error"),
])
def test_connection_network_error(coros_setup, monkeypatch, options, expected_direct, notice):
    """模拟读取授权配置时断网，检查连接模式与浏览器提示，确保网络错误不会泄露请求细节。"""
    path, remote, _ = coros_setup

    def offline(*, direct):
        """核对实际传给 HTTP 客户端的网络选项，并在登记回调前中断。"""
        assert direct is expected_direct
        raise httpx.ConnectError("private-network-details")

    monkeypatch.setattr(coros_auth, "open_client", offline)
    with TestClient(create_app(path, **options), base_url=BASE) as client:
        response = client.post("/api/v1/coros/connect", data={"region": "cn"},
                               headers={"Origin": BASE}, follow_redirects=False)
        assert response.status_code == 303 and not remote.calls
        assert response.headers["Location"] == f"/?coros={notice}"
        page = client.get(response.headers["Location"]).text
        assert ("--coros-proxy" if expected_direct else "--coros-direct") in page
        assert "private-network-details" not in page


def test_oauth_rejects_other_origin_wrong_browser_and_replay(coros_setup):
    """验证外站发起、不同浏览器回调和重放回调都被拒绝。"""
    path, remote, _ = coros_setup
    app = create_app(path)
    with TestClient(app, base_url=BASE) as client, TestClient(app, base_url=BASE) as other:
        request = client.post("/api/v1/coros/connect", json={"region": "cn"}, headers={"Origin": "https://example.com"})
        assert request.status_code == 403 and not remote.calls
        state = begin(client, remote)
        assert callback(other, state, code="test-code").headers["Location"] == "/?coros=invalid"
        assert callback(client, "wrong-state", code="test-code").headers["Location"] == "/?coros=invalid"
        assert remote.calls.count("/oauth2/token") == 0
        assert callback(client, state, code="test-code").headers["Location"] == "/?coros=connected"
        assert callback(client, state, code="test-code").headers["Location"] == "/?coros=expired"
        assert remote.calls.count("/oauth2/token") == 1


def test_authorization_denied_leaves_database_empty(coros_setup):
    """验证用户拒绝授权后，库里没有新档案、连接或凭据。"""
    path, remote, credentials = coros_setup
    with TestClient(create_app(path), base_url=BASE) as client:
        state = begin(client, remote)
        result = callback(client, state, error="access_denied")
        assert result.headers["Location"] == "/?coros=cancelled"
    assert remote.calls == ["/.well-known/oauth-authorization-server", "/connect/register"]
    assert credentials.records == {}
    with connect(path) as db:
        assert not db.execute("SELECT 1 FROM coros_connection").fetchone()


def test_reauthorization_failure_keeps_existing_connection(coros_setup, monkeypatch):
    """验证新授权写库失败时，只清理新凭据并保留原连接。"""
    path, remote, credentials = coros_setup
    with TestClient(create_app(path), base_url=BASE) as client:
        assert callback(client, begin(client, remote), code="test-code").headers["Location"] == "/?coros=connected"
        prior = dict(credentials.records)

        remote.profile = {"isError": True}
        assert callback(client, begin(client, remote), code="test-code").headers["Location"] == "/?coros=failed"
        assert credentials.records == prior

        def fail_save(*_args):
            """模拟数据库拒绝写入新连接。"""
            raise pymysql.OperationalError("test database write failure")

        monkeypatch.setattr(coros_auth, "save_connection", fail_save)
        remote.profile = {"structuredContent": {"weight": 65}}
        assert callback(client, begin(client, remote), code="test-code").headers["Location"] == "/?coros=failed"
        assert credentials.records == prior
    with connect(path) as db:
        assert db.execute("SELECT credential_ref FROM coros_connection").fetchone() == (next(iter(prior)),)
        assert db.execute("SELECT JSON_VALUE(coros_profile_json, '$.data.structured.height' RETURNING UNSIGNED) FROM profile").fetchone() == (178,)


def test_new_connection_replaces_old_credentials_and_keeps_local_profile(coros_setup):
    """验证成功更换连接会清理旧凭据和旧进度，同时保留已有档案字段。"""
    path, remote, credentials = coros_setup
    with TestClient(create_app(path), base_url=BASE) as client:
        assert callback(client, begin(client, remote), code="test-code").headers["Location"] == "/?coros=connected"
        old_ref = next(iter(credentials.records))
        with connect(path) as db:
            db.execute("UPDATE profile SET height_cm=183 WHERE id=1")
            db.execute("INSERT INTO sync_state(account_ref,stream) SELECT account_ref,'activity' FROM coros_connection")

        remote.profile = {"content": [{"type": "text", "text": "Height: 175 cm"}]}
        assert callback(client, begin(client, remote), code="test-code").headers["Location"] == "/?coros=connected"
    assert len(credentials.records) == 1 and old_ref not in credentials.records
    with connect(path) as db:
        saved = json.loads(db.execute("SELECT coros_profile_json FROM profile").fetchone()[0])
        assert db.execute("SELECT height_cm FROM profile").fetchone() == (183,)
        assert saved["data"] == {"text": ["Height: 175 cm"]}
        assert db.execute("SELECT count(*) FROM sync_state").fetchone() == (0,)
