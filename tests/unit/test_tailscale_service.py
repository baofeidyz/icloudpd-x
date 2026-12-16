"""TailscaleService 单元测试：mock CLI（假脚本）驱动全部状态机分支。

假脚本见 tests/fixtures/tailscale_fake.py，行为由环境变量控制。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import pytest
from fixtures.tailscale_fake import FAKE_CLI
from fixtures.tailscale_fake import status_json as _status_json

from backend.app.tailscale import TailscaleConfig, TailscaleError, TailscaleService


@pytest.fixture()
def fake_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setenv("ICLOUDPX_FORCE_TS_UI", "true")  # 模拟容器部署
    cli = tmp_path / "fake-tailscale.sh"
    cli.write_text(FAKE_CLI)
    cli.chmod(0o755)

    status_file = tmp_path / "status.json"
    status_file.write_text(_status_json())
    log_file = tmp_path / "calls.log"
    log_file.write_text("")

    monkeypatch.setenv("TS_TEST_LOG", str(log_file))
    monkeypatch.setenv("TS_STATUS_FILE", str(status_file))
    monkeypatch.setenv("TS_STATUS_RC", "0")
    monkeypatch.setenv("TS_UP_RC", "0")
    monkeypatch.setenv("TS_UP_SLEEP", "0")
    monkeypatch.setenv("TS_LOGOUT_RC", "0")
    monkeypatch.setenv("TS_SERVE_RC", "0")
    serve_file = tmp_path / "serve.json"
    serve_file.write_text("{}")
    monkeypatch.setenv("TS_SERVE_FILE", str(serve_file))
    monkeypatch.delenv("TS_UP_URL_FILE", raising=False)
    return {
        "binary": str(cli),
        "status_file": status_file,
        "log_file": log_file,
        "tmp": tmp_path,
    }


def _service(fake_cli: dict, *, enabled=True, mode="builtin", extra_args="") -> TailscaleService:
    return TailscaleService(
        TailscaleConfig(
            enabled=enabled,
            mode=mode,
            socket="/tmp/unused.sock",
            extra_args=extra_args,
            serve_port=8080,
            binary=fake_cli["binary"],
        )
    )


def _set_status(
    fake_cli: dict, monkeypatch: pytest.MonkeyPatch, text: str, rc: str = "0"
) -> None:
    fake_cli["status_file"].write_text(text)
    monkeypatch.setenv("TS_STATUS_RC", rc)


def _wait_state(svc: TailscaleService, state: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    snap = svc.poll_login()
    while time.monotonic() < deadline:
        snap = svc.poll_login()
        if snap["state"] == state:
            break
        time.sleep(0.05)
    return snap


# ---------- status ----------

def test_status_disabled(fake_cli: dict) -> None:
    snap = _service(fake_cli, enabled=False).status()
    assert snap == {"available": False, "reason": "disabled", "mode": "builtin"}


def test_status_unsupported_on_host(fake_cli: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """非容器部署（无 /.dockerenv 且未强制）：模块不可用，前端据此隐藏导航。"""
    monkeypatch.delenv("ICLOUDPX_FORCE_TS_UI", raising=False)
    snap = _service(fake_cli, enabled=True).status()
    assert snap == {"available": False, "reason": "unsupported-host", "mode": "builtin"}


def test_status_logged_out(fake_cli: dict) -> None:
    snap = _service(fake_cli).status()
    assert snap["available"] is True
    assert snap["running"] is False
    assert snap["backend_state"] == "NeedsLogin"
    assert "serve" not in snap


def test_status_running_with_node_info(fake_cli: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_status(fake_cli, monkeypatch, _status_json(state="Running"))
    snap = _service(fake_cli).status()
    assert snap["running"] is True
    assert snap["ipv4"] == "100.64.1.2"
    assert snap["dns_name"] == "box.tailnet.ts.net"  # 去尾部点
    assert snap["tailnet"] == "tailnet.ts.net"
    assert snap["serve"]["enabled"] is False  # serve status 空对象


def test_status_cli_failure_mapped(fake_cli: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_status(fake_cli, monkeypatch, "", rc="1")
    snap = _service(fake_cli).status()
    assert snap["available"] is False
    assert snap["reason"] == "no-socket"  # 空 stderr → 默认分类


def test_status_permission_keyword(fake_cli: dict) -> None:
    svc = _service(fake_cli)
    assert svc._classify_failure("dial unix /x: permission denied") == "permission"
    assert svc._classify_failure("Failed to connect to local tailscaled") == "no-socket"


# ---------- 登录状态机 ----------

def test_login_full_flow(fake_cli: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    url_file = fake_cli["tmp"] / "url.txt"
    url_file.write_text("https://login.tailscale.com/a/abc123def")
    monkeypatch.setenv("TS_UP_URL_FILE", str(url_file))
    monkeypatch.setenv("TS_UP_SLEEP", "30")

    svc = _service(fake_cli)
    snap = svc.start_login()
    assert snap["state"] in ("pending", "waiting-url", "url-ready")

    snap = _wait_state(svc, "url-ready")
    assert snap["state"] == "url-ready"
    assert snap["url"] == "https://login.tailscale.com/a/abc123def"

    # 用户完成认证：daemon 状态切 Running → poll 判 running 并清理进程
    _set_status(fake_cli, monkeypatch, _status_json(state="Running"))
    snap = svc.poll_login()
    assert snap["state"] == "running"

    # 会话已终态，重复发起 → ALREADY_LOGGED_IN
    with pytest.raises(TailscaleError) as ei:
        svc.start_login()
    assert ei.value.code == "ALREADY_LOGGED_IN"


def test_login_up_exits_without_url_marks_failed(fake_cli: dict) -> None:
    svc = _service(fake_cli)
    svc.start_login()
    snap = _wait_state(svc, "failed")
    assert snap["state"] == "failed"
    assert "rc=0" in snap["error"]


def test_login_concurrent_returns_same_session(
    fake_cli: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    url_file = fake_cli["tmp"] / "url.txt"
    url_file.write_text("https://login.tailscale.com/a/xyz789")
    monkeypatch.setenv("TS_UP_URL_FILE", str(url_file))
    monkeypatch.setenv("TS_UP_SLEEP", "30")
    svc = _service(fake_cli)
    s1 = svc.start_login()
    s2 = svc.start_login()  # 幂等：同一会话
    assert s1["session_id"] == s2["session_id"]
    svc._stop_proc(svc._session)


def test_poll_without_session(fake_cli: dict) -> None:
    with pytest.raises(TailscaleError) as ei:
        _service(fake_cli).poll_login()
    assert ei.value.code == "NO_SESSION"


def test_login_unavailable_raises(fake_cli: dict) -> None:
    with pytest.raises(TailscaleError) as ei:
        _service(fake_cli, enabled=False).start_login()
    assert ei.value.code == "UNAVAILABLE"


# ---------- 零泄露 ----------

def test_auth_url_never_logged(
    fake_cli: dict, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    url_file = fake_cli["tmp"] / "url.txt"
    secret_url = "https://login.tailscale.com/a/TOPSECRETTOKEN"
    url_file.write_text(secret_url)
    monkeypatch.setenv("TS_UP_URL_FILE", str(url_file))
    monkeypatch.setenv("TS_UP_SLEEP", "30")

    with caplog.at_level(logging.DEBUG, logger="backend.app.tailscale.service"):
        svc = _service(fake_cli)
        svc.start_login()
        snap = _wait_state(svc, "url-ready")
        assert snap["state"] == "url-ready"
    all_logs = "\n".join(str(r.getMessage()) for r in caplog.records)
    assert secret_url not in all_logs
    svc._stop_proc(svc._session)


# ---------- 登出 / serve ----------

def test_logout_requires_running(fake_cli: dict) -> None:
    with pytest.raises(TailscaleError) as ei:
        _service(fake_cli).logout()
    assert ei.value.code == "NOT_LOGGED_IN"


def test_logout_ok(fake_cli: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_status(fake_cli, monkeypatch, _status_json(state="Running"))
    assert _service(fake_cli).logout() == {"status": "logged_out"}


def test_serve_requires_builtin_mode(fake_cli: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_status(fake_cli, monkeypatch, _status_json(state="Running"))
    with pytest.raises(TailscaleError) as ei:
        _service(fake_cli, mode="external").set_serve(True)
    assert ei.value.code == "UNSUPPORTED_IN_EXTERNAL_MODE"


def test_serve_enable_disable(fake_cli: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_status(fake_cli, monkeypatch, _status_json(state="Running"))
    svc = _service(fake_cli)
    assert svc.set_serve(True) == {"status": "serve_enabled"}
    assert svc.set_serve(False) == {"status": "serve_disabled"}


def test_serve_not_logged_in(fake_cli: dict) -> None:
    with pytest.raises(TailscaleError) as ei:
        _service(fake_cli).set_serve(True)
    assert ei.value.code == "NOT_LOGGED_IN"


# ---------- stderr 排水（change: security-contract-fixes D2） ----------

def test_login_mass_stderr_does_not_deadlock(
    fake_cli: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """up 进程输出远超管道缓冲的 stderr 后仍按退出码落终态（不挂死）。

    此前 stderr=PIPE 无人排水：写满 ~64KB 缓冲后子进程阻塞，会话永久 pending。
    """
    url_file = fake_cli["tmp"] / "url.txt"
    url_file.write_text("https://login.tailscale.com/a/deadlocktest")
    monkeypatch.setenv("TS_UP_URL_FILE", str(url_file))
    monkeypatch.setenv("TS_UP_STDERR_LINES", "5000")  # ~250KB >> 64KB 管道缓冲
    # 旧实现（stderr 无人排水）下子进程写满缓冲即永久阻塞，proc.wait() 不返回，
    # 会话卡在 url-ready；排水后进程正常退出 rc=1 → 落 failed
    monkeypatch.setenv("TS_UP_SLEEP", "0")
    monkeypatch.setenv("TS_UP_RC", "1")  # URL 打印后以失败退出 → 终态 failed

    svc = _service(fake_cli)
    svc.start_login()
    snap = _wait_state(svc, "failed", timeout=15.0)
    assert snap["state"] == "failed"
    # 错误尾行来自 stderr 排水缓冲（有界），而非挂死后无错误信息
    assert "logplane noise line" in (snap.get("error") or "")
    svc._stop_proc(svc._session)


def test_login_stderr_tail_captured(fake_cli: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """失败时错误尾行来自 stderr 排水缓冲（有界，尾行优先）。"""
    url_file = fake_cli["tmp"] / "url.txt"
    url_file.write_text("https://login.tailscale.com/a/stderrtail")
    monkeypatch.setenv("TS_UP_URL_FILE", str(url_file))
    monkeypatch.setenv("TS_UP_STDERR_LINES", "3")
    monkeypatch.setenv("TS_UP_RC", "1")

    svc = _service(fake_cli)
    svc.start_login()
    snap = _wait_state(svc, "failed", timeout=10.0)
    assert snap["state"] == "failed"
    assert "logplane noise line" in (snap.get("error") or "")
    svc._stop_proc(svc._session)
