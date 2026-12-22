"""Tailscale 管理 API 集成测试：鉴权、状态各分支、登录轮询生命周期、错误码。"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from fixtures.tailscale_fake import fake_cli_script, status_json

from backend.app.adapters.fake.adapter import FakeAdapter
from backend.app.api.app import create_app
from backend.app.service import ServiceContainer
from backend.app.tailscale import TailscaleConfig, TailscaleService


@pytest.fixture()
def ts_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """构建指向假 CLI 的 TailscaleService 所需文件与环境。"""
    monkeypatch.setenv("ICLOUDPX_FORCE_TS_UI", "true")  # 模拟容器部署
    cli = tmp_path / "fake-tailscale.sh"
    log_file = tmp_path / "calls.log"
    log_file.write_text("")
    cli.write_text(fake_cli_script(str(log_file)))  # 日志路径写死在脚本里，见该函数说明
    cli.chmod(0o755)
    status_file = tmp_path / "status.json"
    status_file.write_text(status_json())
    url_file = tmp_path / "url.txt"
    serve_file = tmp_path / "serve.json"
    serve_file.write_text("{}")
    monkeypatch.setenv("TS_TEST_LOG", str(log_file))
    monkeypatch.setenv("TS_STATUS_FILE", str(status_file))
    monkeypatch.setenv("TS_SERVE_FILE", str(serve_file))
    monkeypatch.setenv("TS_STATUS_RC", "0")
    monkeypatch.setenv("TS_SERVE_RC", "0")
    monkeypatch.setenv("TS_UP_RC", "0")
    monkeypatch.setenv("TS_UP_SLEEP", "0")
    monkeypatch.setenv("TS_LOGOUT_RC", "0")
    return {
        "binary": str(cli),
        "status_file": status_file,
        "url_file": url_file,
        "tmp": tmp_path,
    }


def _make_service(binary: str, enabled: bool = True) -> TailscaleService:
    return TailscaleService(
        TailscaleConfig(
            enabled=enabled,
            mode="builtin",
            socket="/tmp/unused.sock",
            extra_args="",
            serve_port=7788,
            binary=binary,
        )
    )


@pytest.fixture()
def client(tmp_path, monkeypatch, ts_files):
    monkeypatch.setenv("ICLOUD_BACKUP_DB", str(tmp_path / "ts.db"))
    photos = tmp_path / "photos"
    photos.mkdir()
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'ts.db'}",
        adapter=FakeAdapter([]),
        storage_root_path=str(photos),
    )
    container.bootstrap_account()
    ts = _make_service(ts_files["binary"])
    app = create_app(container, tailscale_service=ts)
    with TestClient(app) as c:
        yield c, ts, ts_files
        # 清理可能驻留的登录进程（up 带 sleep 的用例）
        if ts._session is not None:
            ts._stop_proc(ts._session)


def login(c: TestClient) -> dict:
    r = c.post("/api/v1/auth/setup", json={"password": "correct horse"})
    assert r.status_code == 200
    return {"X-CSRF-Token": r.json()["csrf_token"]}


def test_requires_auth(client) -> None:
    c, _, _ = client
    assert c.get("/api/v1/tailscale/status").status_code == 401
    assert c.post("/api/v1/tailscale/login").status_code == 401
    assert c.get("/api/v1/tailscale/login/poll").status_code == 401
    assert c.post("/api/v1/tailscale/logout").status_code == 401
    assert c.post("/api/v1/tailscale/serve", json={"enabled": True}).status_code == 401


def test_csrf_refetch_after_page_refresh(client) -> None:
    """刷新后内存 CSRF token 丢失：凭会话 cookie 重新获取的 token 必须可用于写请求。"""
    c, _, _ = client
    login(c)  # 模拟登录后整页刷新：仅保留 cookie，丢弃原 CSRF
    r = c.get("/api/v1/auth/csrf")  # 带 cookie 即代表有效会话
    assert r.status_code == 200
    fresh = r.json()["csrf_token"]
    assert fresh
    r = c.post(
        "/api/v1/tailscale/logout", headers={"X-CSRF-Token": fresh}
    )  # cookie 由 client 级会话保持
    assert r.status_code == 409  # NOT_LOGGED_IN（业务错误而非 403 CSRF）
    assert r.json()["error"]["code"] == "NOT_LOGGED_IN"


def test_status_logged_out(client) -> None:
    c, _, _ = client
    r = c.get("/api/v1/tailscale/status")
    assert r.status_code == 401
    auth = login(c)
    r = c.get("/api/v1/tailscale/status", headers=auth)
    assert r.status_code == 200
    data = r.json()
    assert data["available"] is True
    assert data["running"] is False
    assert data["mode"] == "builtin"


def test_login_poll_lifecycle(client) -> None:
    c, _, _ = client
    auth = login(c)

    # 404：无会话时 poll
    r = c.get("/api/v1/tailscale/login/poll", headers=auth)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "NO_SESSION"

    # 发起登录：up 立即退出（无 URL）→ failed 分支
    r = c.post("/api/v1/tailscale/login", headers=auth)
    assert r.status_code == 202
    session_id = r.json()["session_id"]

    deadline = time.monotonic() + 5
    state = None
    payload = {}
    while time.monotonic() < deadline:
        r = c.get("/api/v1/tailscale/login/poll", headers=auth)
        assert r.status_code == 200
        payload = r.json()
        state = payload["state"]
        if state == "failed":
            break
        time.sleep(0.05)
    assert state == "failed"
    assert payload["session_id"] == session_id
    assert "error" in payload


def test_login_url_roundtrip(client, monkeypatch) -> None:
    c, _, env = client
    auth = login(c)
    env["url_file"].write_text("https://login.tailscale.com/a/integration0K")
    monkeypatch.setenv("TS_UP_URL_FILE", str(env["url_file"]))
    monkeypatch.setenv("TS_UP_SLEEP", "30")

    r = c.post("/api/v1/tailscale/login", headers=auth)
    assert r.status_code == 202

    deadline = time.monotonic() + 5
    data = {}
    while time.monotonic() < deadline:
        data = c.get("/api/v1/tailscale/login/poll", headers=auth).json()
        if data.get("state") == "url-ready":
            break
        time.sleep(0.05)
    assert data["url"] == "https://login.tailscale.com/a/integration0K"


def test_logout_not_logged_in_code(client) -> None:
    c, _, _ = client
    auth = login(c)
    r = c.post("/api/v1/tailscale/logout", headers=auth)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "NOT_LOGGED_IN"


def test_serve_not_logged_in_code(client) -> None:
    c, _, _ = client
    auth = login(c)
    r = c.post("/api/v1/tailscale/serve", headers=auth, json={"enabled": True})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "NOT_LOGGED_IN"


def test_disabled_reason_when_env_off(tmp_path, monkeypatch, ts_files) -> None:
    monkeypatch.setenv("ICLOUD_BACKUP_DB", str(tmp_path / "ts2.db"))
    photos = tmp_path / "photos"
    photos.mkdir()
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'ts2.db'}",
        adapter=FakeAdapter([]),
        storage_root_path=str(photos),
    )
    container.bootstrap_account()
    ts = _make_service(ts_files["binary"], enabled=False)
    app = create_app(container, tailscale_service=ts)
    with TestClient(app) as c:
        auth = login(c)
        r = c.get("/api/v1/tailscale/status", headers=auth)
        assert r.status_code == 200
        assert r.json() == {"available": False, "reason": "disabled", "mode": "builtin"}
        # disabled 下发起登录 → 503 UNAVAILABLE
        r = c.post("/api/v1/tailscale/login", headers=auth)
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "UNAVAILABLE"
