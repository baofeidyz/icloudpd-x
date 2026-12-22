"""HttpTransport 代理行为：真实 requests + 本地 socket，不出网、不用真 token。

背景：api.telegram.org 在部分网络需代理才可达。requests 默认 trust_env，标准环境变量
HTTPS_PROXY / https_proxy / ALL_PROXY + NO_PROXY 原生生效，HttpTransport 从不关闭它——
容器里只要把这些变量传进 environment 即可。本测试锁定该契约：
- 配置了 HTTPS_PROXY → 请求经代理（本地假代理收到 CONNECT）；
- 未配置 → 直连；NO_PROXY 命中 → 直连且代理不被触碰；
- proxy_configured() 如实反映上述状态（只返回布尔，代理 URL 可能含凭证，不外露）。
"""

from __future__ import annotations

import json
import socket
import threading
import urllib.request
from collections.abc import Generator

import pytest
import requests

from backend.app.channel.telegram import HttpTransport

PROXY_ENV = (
    "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy",
    "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy",
)


@pytest.fixture(autouse=True)
def hermetic_proxies(monkeypatch):
    """清空代理环境变量，并让 requests 只看环境变量（macOS 上 urllib 还会读系统代理）。"""
    for key in PROXY_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(requests.utils, "getproxies", urllib.request.getproxies_environment)


class OneShotServer:
    """监听 127.0.0.1 随机端口，记录每个连接的首行（请求行 / CONNECT 行）。

    direct=True：以 200 + Bot API 形状的 JSON 应答（模拟 Telegram）；False：直接断开
    （模拟不可用代理：requests 据此抛 ProxyError）。
    """

    def __init__(self, *, direct: bool) -> None:
        self.direct = direct
        self.first_lines: list[str] = []
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(2)
                data = b""
                try:
                    while b"\r\n" not in data:
                        chunk = conn.recv(1024)
                        if not chunk:
                            break
                        data += chunk
                except OSError:
                    pass
                if data:
                    self.first_lines.append(data.split(b"\r\n", 1)[0].decode("latin-1"))
                if self.direct:
                    body = json.dumps({"ok": True, "result": []}).encode()
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                        + str(len(body)).encode()
                        + b"\r\nConnection: close\r\n\r\n"
                        + body
                    )

    def close(self) -> None:
        self._sock.close()


@pytest.fixture()
def fake_proxy() -> Generator[OneShotServer]:
    server = OneShotServer(direct=False)
    yield server
    server.close()


@pytest.fixture()
def fake_origin() -> Generator[OneShotServer]:
    server = OneShotServer(direct=True)
    yield server
    server.close()


def test_https_requests_go_through_configured_proxy(fake_proxy, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{fake_proxy.port}")
    transport = HttpTransport("123:abc", api_base="https://telegram.invalid/bot{token}")
    # 假代理直接断开 → ConnectionError(RemoteDisconnected)；若代理拒绝连接则为子类 ProxyError。
    # 真正的证据是代理收到了 CONNECT 目标行。
    with pytest.raises(requests.exceptions.ConnectionError):
        transport.get_updates(0, 1)
    assert fake_proxy.first_lines[0].startswith("CONNECT telegram.invalid:443 ")
    assert transport.proxy_configured() is True


def test_direct_connection_when_no_proxy_configured(fake_origin):
    transport = HttpTransport("123:abc", api_base=f"http://127.0.0.1:{fake_origin.port}/bot{{token}}")
    assert transport.get_updates(0, 1) == {"ok": True, "result": []}
    assert fake_origin.first_lines[0].startswith("GET /bot123:abc/getUpdates?")
    assert transport.proxy_configured() is False


def test_no_proxy_bypasses_proxy_for_listed_hosts(fake_origin, fake_proxy, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{fake_proxy.port}")
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{fake_proxy.port}")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    transport = HttpTransport("123:abc", api_base=f"http://127.0.0.1:{fake_origin.port}/bot{{token}}")
    assert transport.proxy_configured() is False  # NO_PROXY 命中 → 不走代理
    assert transport.get_updates(0, 1) == {"ok": True, "result": []}
    assert fake_proxy.first_lines == []
    assert fake_origin.first_lines[0].startswith("GET /bot123:abc/getUpdates?")


def test_lowercase_proxy_env_vars_are_honored(fake_proxy, monkeypatch):
    """小写 https_proxy / http_proxy 同样生效（requests 与 curl/wget 一致：小写优先）。"""
    monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{fake_proxy.port}")
    transport = HttpTransport("123:abc", api_base="https://telegram.invalid/bot{token}")
    with pytest.raises(requests.exceptions.ConnectionError):
        transport.get_updates(0, 1)
    assert fake_proxy.first_lines[0].startswith("CONNECT telegram.invalid:443 ")
    assert transport.proxy_configured() is True


def test_lowercase_no_proxy_bypasses(fake_origin, fake_proxy, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{fake_proxy.port}")
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{fake_proxy.port}")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    transport = HttpTransport("123:abc", api_base=f"http://127.0.0.1:{fake_origin.port}/bot{{token}}")
    assert transport.proxy_configured() is False
    assert transport.get_updates(0, 1) == {"ok": True, "result": []}
    assert fake_proxy.first_lines == []


def test_empty_proxy_variable_means_direct(fake_origin, monkeypatch):
    """部署层约定：HTTPS_PROXY 为空 = 直连（保持现有行为）。"""
    monkeypatch.setenv("HTTP_PROXY", "")
    monkeypatch.setenv("HTTPS_PROXY", "")
    transport = HttpTransport("123:abc", api_base=f"http://127.0.0.1:{fake_origin.port}/bot{{token}}")
    assert transport.proxy_configured() is False
    assert transport.get_updates(0, 1) == {"ok": True, "result": []}
    assert fake_origin.first_lines[0].startswith("GET /bot123:abc/getUpdates?")


def test_unsupported_or_malformed_proxy_url_is_classified_as_proxy_config(monkeypatch):
    """畸形 / 协议不支持的代理地址：requests 抛 InvalidURL / InvalidSchema（RequestException），
    既不出网也不崩溃；classify_poll_error 把它们归为 proxy_config（可读原因）。"""
    from backend.app.channel.telegram import classify_poll_error

    for bad in ("foo://127.0.0.1:1", "socks5://127.0.0.1:1", "http://[bad", "://x"):
        monkeypatch.setenv("HTTPS_PROXY", bad)
        transport = HttpTransport("123:abc", api_base="https://telegram.invalid/bot{token}")
        assert transport.proxy_configured() is True
        with pytest.raises(requests.exceptions.RequestException) as exc_info:
            transport.get_updates(0, 1)
        assert classify_poll_error(exc_info.value) == "proxy_config", bad


def test_proxy_credentials_are_not_exposed_by_transport(fake_proxy, monkeypatch):
    """带 user:pass@ 的代理：transport 只回传布尔，记录到的只有 CONNECT 目标行，凭证不外露。"""
    monkeypatch.setenv("HTTPS_PROXY", f"http://alice:S3cretPass@127.0.0.1:{fake_proxy.port}")
    transport = HttpTransport("123:abc", api_base="https://telegram.invalid/bot{token}")
    assert transport.proxy_configured() is True
    with pytest.raises(requests.exceptions.ConnectionError):
        transport.get_updates(0, 1)
    assert "S3cretPass" not in " ".join(fake_proxy.first_lines)


class _Resp:
    def __init__(self, ok: bool, payload: dict) -> None:
        self.ok = ok
        self._payload = payload

    def json(self) -> dict:
        return self._payload


def test_edit_unchanged_text_counts_as_success():
    """文本未变化时 Telegram 报 400 "message is not modified"：视为编辑成功。

    否则流式推送会把它误判成「消息已删除」而重发一条重复的进度消息。
    """
    class Session:
        def post(self, url, json, timeout):
            return _Resp(False, {"ok": False, "error_code": 400,
                                 "description": "Bad Request: message is not modified: ..."})

    t = HttpTransport("T")
    t._session = Session()
    assert t.edit_message_text(1, 5, "same") is True


def test_edit_other_failure_is_failure():
    class Session:
        def post(self, url, json, timeout):
            return _Resp(False, {"ok": False, "error_code": 400,
                                 "description": "Bad Request: message to edit not found"})

    t = HttpTransport("T")
    t._session = Session()
    assert t.edit_message_text(1, 5, "x") is False
