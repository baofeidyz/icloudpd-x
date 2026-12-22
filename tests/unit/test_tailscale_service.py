"""TailscaleService 单元测试：mock CLI（假脚本）驱动全部状态机分支。

假脚本见 tests/fixtures/tailscale_fake.py，行为由环境变量控制。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import pytest
from fixtures.tailscale_fake import fake_cli_script
from fixtures.tailscale_fake import status_json as _status_json

from backend.app.tailscale import TailscaleConfig, TailscaleError, TailscaleService


@pytest.fixture()
def fake_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setenv("ICLOUDPX_FORCE_TS_UI", "true")  # 模拟容器部署
    cli = tmp_path / "fake-tailscale.sh"
    log_file = tmp_path / "calls.log"
    log_file.write_text("")
    cli.write_text(fake_cli_script(str(log_file)))  # 日志路径写死在脚本里，见该函数说明
    cli.chmod(0o755)

    status_file = tmp_path / "status.json"
    status_file.write_text(_status_json())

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
            serve_port=7788,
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


def test_cmd_prefix_sudo_toggle() -> None:
    """TS_CLI_SUDO=true 时经 sudo -n 以 root 执行 CLI（容器降权部署）。"""
    base = dict(
        enabled=True, mode="builtin", socket="/tmp/s.sock", extra_args="", serve_port=7788
    )
    assert TailscaleConfig(**base).cmd_prefix() == []
    assert TailscaleConfig(sudo=True, **base).cmd_prefix() == ["sudo", "-n"]


def test_status_null_ips_needslogin(
    fake_cli: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """未登录时 status --json 返回 "TailscaleIPs": null，不得崩溃（曾抛 TypeError）。"""
    _set_status(fake_cli, monkeypatch, '{"BackendState": "NeedsLogin", "TailscaleIPs": null}')
    snap = _service(fake_cli).status()
    assert snap["available"] is True
    assert snap["running"] is False
    assert snap["ipv4"] is None


# ---------- 登录状态机 ----------

def test_login_full_flow(fake_cli: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """真实 tailscale 把认证 URL 打到 stderr：stderr 路径必须解析出 url-ready。"""
    url_file = fake_cli["tmp"] / "url.txt"
    url_file.write_text("https://login.tailscale.com/a/abc123def")
    monkeypatch.setenv("TS_UP_URL_FILE", str(url_file))
    monkeypatch.setenv("TS_UP_SLEEP", "30")
    monkeypatch.delenv("TS_UP_URL_STREAM", raising=False)  # 默认 stderr

    svc = _service(fake_cli)
    snap = svc.start_login()
    assert snap["state"] in ("pending", "waiting-url", "url-ready")

    snap = _wait_state(svc, "url-ready")
    assert snap["state"] == "url-ready"
    assert snap["url"] == "https://login.tailscale.com/a/abc123def"


def test_login_url_from_stdout_fallback(fake_cli: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """兜底：个别版本/封装把 URL 打到 stdout 时也要能解析。"""
    url_file = fake_cli["tmp"] / "url.txt"
    url_file.write_text("https://login.tailscale.com/a/stdout42")
    monkeypatch.setenv("TS_UP_URL_FILE", str(url_file))
    monkeypatch.setenv("TS_UP_SLEEP", "30")
    monkeypatch.setenv("TS_UP_URL_STREAM", "stdout")

    svc = _service(fake_cli)
    svc.start_login()
    snap = _wait_state(svc, "url-ready")
    assert snap["state"] == "url-ready"
    assert snap["url"] == "https://login.tailscale.com/a/stdout42"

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

def test_login_success_reapplies_hostname(
    fake_cli: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """登录 up 重置 prefs、冲掉登录前设置的主机名 → 成功后必须重设（默认 icloudpd-x）。

    Unraid 容器主机名是随机 ID 且模板不固定 hostname，不重设则 MagicDNS 名不可读。
    """
    url_file = fake_cli["tmp"] / "url.txt"
    url_file.write_text("https://login.tailscale.com/a/hostfix")
    monkeypatch.setenv("TS_UP_URL_FILE", str(url_file))
    monkeypatch.setenv("TS_UP_SLEEP", "30")

    svc = _service(fake_cli)
    svc.start_login()
    assert _wait_state(svc, "url-ready")["state"] == "url-ready"
    # dns_name 已是新名 → 等待循环立即退出，测试不拖慢
    _set_status(
        fake_cli, monkeypatch, _status_json(state="Running", dns="icloudpd-x.tailnet.ts.net")
    )
    assert _wait_state(svc, "running")["state"] == "running"
    with open(fake_cli["log_file"]) as f:
        assert "--hostname=icloudpd-x" in f.read()


def test_login_hostname_not_touched_in_external_mode(
    fake_cli: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """external 模式 daemon 属宿主机插件，节点名由宿主管理，登录后不得代管。"""
    url_file = fake_cli["tmp"] / "url.txt"
    url_file.write_text("https://login.tailscale.com/a/external")
    monkeypatch.setenv("TS_UP_URL_FILE", str(url_file))
    monkeypatch.setenv("TS_UP_SLEEP", "30")

    svc = _service(fake_cli, mode="external")
    svc.start_login()
    assert _wait_state(svc, "url-ready")["state"] == "url-ready"
    _set_status(fake_cli, monkeypatch, _status_json(state="Running"))
    assert _wait_state(svc, "running")["state"] == "running"
    with open(fake_cli["log_file"]) as f:
        assert "--hostname=" not in f.read()


def test_login_success_auto_serves(fake_cli: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """网页登录成功后自动开启 serve（entrypoint 只覆盖启动路径，未登录时必失败）。"""
    url_file = fake_cli["tmp"] / "url.txt"
    url_file.write_text("https://login.tailscale.com/a/autoserve")
    monkeypatch.setenv("TS_UP_URL_FILE", str(url_file))
    monkeypatch.setenv("TS_UP_SLEEP", "30")

    svc = _service(fake_cli)
    svc.start_login()
    assert _wait_state(svc, "url-ready")["state"] == "url-ready"
    # 用户完成授权：daemon 切 Running → finalize 判定登录成功 → 自动 serve
    _set_status(fake_cli, monkeypatch, _status_json(state="Running"))
    snap = _wait_state(svc, "running")
    assert snap["state"] == "running"
    # serve --bg 已被自动调用（argv 日志逐参数一行）
    with open(fake_cli["log_file"]) as f:
        assert "--bg" in f.read()


def test_auto_serve_reconfigures_stale_hostname(
    fake_cli: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """serve 记录挂在旧主机名上（容器曾用随机 ID）→ reset 后按现名重配。"""
    url_file = fake_cli["tmp"] / "url.txt"
    url_file.write_text("https://login.tailscale.com/a/stale")
    monkeypatch.setenv("TS_UP_URL_FILE", str(url_file))
    monkeypatch.setenv("TS_UP_SLEEP", "30")
    # serve status 返回旧主机名的记录（status fixture 的 dns 是 box.tailnet.ts.net → 不匹配）
    serve_file = fake_cli["tmp"] / "serve.json"
    serve_file.write_text(
        '{"Web": {"609ae4dbbd75.manee-qilin.ts.net:443": {"Handlers": {}}}}'
    )
    monkeypatch.setenv("TS_SERVE_FILE", str(serve_file))

    svc = _service(fake_cli)
    svc.start_login()
    assert _wait_state(svc, "url-ready")["state"] == "url-ready"
    _set_status(fake_cli, monkeypatch, _status_json(state="Running"))
    snap = _wait_state(svc, "running")
    assert snap["state"] == "running"
    with open(fake_cli["log_file"]) as f:
        log = f.read()
    assert "reset" in log and "--bg" in log  # 先清残留再重配


def test_auto_serve_disabled(fake_cli: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    url_file = fake_cli["tmp"] / "url.txt"
    url_file.write_text("https://login.tailscale.com/a/noserve")
    monkeypatch.setenv("TS_UP_URL_FILE", str(url_file))
    monkeypatch.setenv("TS_UP_SLEEP", "30")

    svc = _service(fake_cli)
    svc._cfg.serve_auto = False
    svc.start_login()
    assert _wait_state(svc, "url-ready")["state"] == "url-ready"
    _set_status(fake_cli, monkeypatch, _status_json(state="Running"))
    snap = _wait_state(svc, "running")
    assert snap["state"] == "running"
    with open(fake_cli["log_file"]) as f:
        assert "--bg" not in f.read()  # serve_auto=False：登录成功也不调 serve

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
