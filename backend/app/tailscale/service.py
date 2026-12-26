"""Tailscale 管理服务：CLI subprocess 封装 + 登录会话状态机。

设计（design.md D2/D3/D5）：
- 所有操作经 ``tailscale --socket=<path> <sub>`` subprocess，CLI 是唯一稳定契约；
- 登录 = 后台 ``up`` 进程 + 读者线程逐行解析认证 URL + poll 状态机；
- 秘密零泄露：认证 URL/auth key 只存内存并仅经鉴权 API 返回，日志只记状态变迁。
"""

from __future__ import annotations

import collections
import json
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from backend.app.lifecycle import stopping

logger = logging.getLogger(__name__)

AUTH_URL_RE = re.compile(r"https://login\.tailscale\.com/a/[0-9A-Za-z]+")
LOGIN_TIMEOUT_S = 600  # 会话级超时：登录进程超过即 kill 并判失败
CLI_TIMEOUT_S = 15

TERMINAL_STATES = ("running", "failed")


def in_container() -> bool:
    """Docker/podman 容器内运行时为 True；非容器部署（裸机/venv）时 Tailscale 模块不出现。"""
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        return True
    return os.environ.get("ICLOUDPX_FORCE_TS_UI", "").lower() == "true"


class TailscaleError(Exception):
    """业务错误 → API 层映射为统一错误结构。"""

    def __init__(self, code: str, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass
class TailscaleConfig:
    enabled: bool
    mode: str  # 生效模式：builtin / external（entrypoint 探测后经 TS_EFFECTIVE_MODE 传入）
    socket: str
    extra_args: str
    serve_port: int
    binary: str = "tailscale"
    sudo: bool = False  # 经 sudo -n 以 root 执行 CLI（容器内降权部署；entrypoint 配好 sudoers）
    serve_auto: bool = True  # 登录成功后自动开启 serve（TAILSCALE_SERVE=false 关闭）
    # 节点主机名（tailnet 内 MagicDNS 名）：登录会重置 prefs、冲掉登录前的设置，
    # 回落到容器主机名（Docker 随机 ID，Unraid 默认不固定）——登录成功后须重设一次
    hostname: str = "icloudpd-x"

    @classmethod
    def from_env(cls, env: dict | None = None) -> TailscaleConfig:
        e = env if env is not None else os.environ
        return cls(
            enabled=e.get("TAILSCALE_ENABLED", "true").lower() == "true",
            mode=e.get("TS_EFFECTIVE_MODE", e.get("TAILSCALE_MODE", "auto")).lower(),
            socket=e.get("TS_SOCKET", "/var/run/tailscale/tailscaled.sock"),
            extra_args=e.get("TAILSCALE_EXTRA_ARGS", ""),
            serve_port=int(e.get("TAILSCALE_SERVE_PORT", e.get("PORT", "7788"))),
            binary=e.get("TS_CLI_PATH", "tailscale"),
            sudo=e.get("TS_CLI_SUDO", "").lower() == "true",
            serve_auto=e.get("TAILSCALE_SERVE", "true").lower() != "false",
            hostname=e.get("TAILSCALE_HOSTNAME", "icloudpd-x"),
        )

    def cmd_prefix(self) -> list[str]:
        """CLI 调用前缀：容器降权部署时经 sudo 以 root 执行（-n 拒绝交互式提示）。

        为什么不靠 operator：未登录的全新 daemon 上，`tailscale up` 内部会经
        /localapi/v0/start 重置 prefs，把 OperatorUser 一并清掉，随后紧接的
        login 请求即被拒（PermitWrite 只认 root/operator）。root 调用不受影响。
        """
        return ["sudo", "-n"] if self.sudo else []


class TailscaleService:
    """无状态 CLI 封装 + 单一进行中登录会话。"""

    def __init__(self, config: TailscaleConfig, cli_timeout: int = CLI_TIMEOUT_S) -> None:
        self._cfg = config
        self._cli_timeout = cli_timeout
        self._lock = threading.Lock()
        self._session: dict | None = None  # 见 _new_session / _snapshot

    # ---------- CLI 基础 ----------

    def _cli(self, args: list[str], timeout: int | None = None) -> tuple[int, str, str]:
        if stopping.is_set():
            raise TailscaleError("STOPPING", "Service stopping", 503)
        cmd = [*self._cfg.cmd_prefix(), self._cfg.binary, f"--socket={self._cfg.socket}", *args]
        try:
            proc = subprocess.run(  # noqa: S603
                cmd, capture_output=True, text=True, timeout=timeout or self._cli_timeout
            )
        except FileNotFoundError as exc:
            raise TailscaleError("CLI_MISSING", f"tailscale cli not found: {exc}", 503) from exc
        except subprocess.TimeoutExpired as exc:
            raise TailscaleError("CLI_TIMEOUT", "tailscale cli timed out", 504) from exc
        return proc.returncode, proc.stdout, proc.stderr

    @staticmethod
    def _err_tail(stderr: str, lines: int = 3) -> str:
        kept = [ln for ln in stderr.strip().splitlines() if ln.strip()]
        return " | ".join(kept[-lines:])[:300]

    @staticmethod
    def _classify_failure(stderr: str) -> str:
        low = stderr.lower()
        if "permission denied" in low or "access denied" in low:
            return "permission"
        return "no-socket"

    # ---------- 状态 ----------

    def status(self) -> dict:
        # 非 Docker 部署：模块整体不出现（前端据此隐藏导航），API 返回 unsupported
        if not in_container():
            return {"available": False, "reason": "unsupported-host", "mode": self._cfg.mode}
        if not self._cfg.enabled:
            return {"available": False, "reason": "disabled", "mode": self._cfg.mode}

        rc, out, err = self._cli(["status", "--json"], timeout=10)
        if rc != 0:
            return {
                "available": False,
                "reason": self._classify_failure(err),
                "mode": self._cfg.mode,
                "detail": self._err_tail(err, lines=1),
            }

        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return {"available": False, "reason": "no-socket", "mode": self._cfg.mode}

        backend_state = str(data.get("BackendState", "Unknown"))
        running = backend_state == "Running"
        # 未登录时 tailscale 返回 "TailscaleIPs": null（键存在值为 null），不能直接迭代
        ips = [ip for ip in (data.get("TailscaleIPs") or []) if isinstance(ip, str)]
        ipv4 = next((ip for ip in ips if "." in ip and not ip.startswith("fd")), None)
        self_info = data.get("Self") or {}
        dns_name = str(self_info.get("DNSName", "") or "").removesuffix(".")
        tailnet = ((data.get("CurrentTailnet") or {}).get("Name")) or None

        result: dict = {
            "available": True,
            "mode": self._cfg.mode,
            "running": running,
            "backend_state": backend_state,
            "ipv4": ipv4,
            "dns_name": dns_name or None,
            "tailnet": tailnet,
        }
        if running and self._cfg.mode != "external":
            result["serve"] = self._serve_status()
        return result

    def _serve_status(self) -> dict:
        rc, out, err = self._cli(["serve", "status", "--json"], timeout=10)
        if rc != 0:
            return {"enabled": None, "detail": self._err_tail(err, lines=1)}
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return {"enabled": None}
        web = data.get("Web") if isinstance(data, dict) else None
        tcp = data.get("TCP") if isinstance(data, dict) else None
        entries = web if isinstance(web, dict) else (tcp if isinstance(tcp, dict) else {})
        url = next(iter(entries), None) if entries else None
        return {"enabled": bool(entries), "url": url}

    # ---------- 登录会话（D3：后台进程 + 内存单例 + 轮询） ----------

    def _new_session(self, proc: subprocess.Popen[str]) -> dict:
        return {
            "session_id": uuid.uuid4().hex[:12],
            "proc": proc,
            "state": "pending",  # pending → waiting-url → url-ready → running / failed
            "url": None,
            "error": None,
            "started_at": time.monotonic(),
        }

    def _snapshot(self, session: dict, include_url: bool = True) -> dict:
        snap = {
            "session_id": session["session_id"],
            "state": session["state"],
            "elapsed": round(time.monotonic() - session["started_at"], 1),
        }
        if session["error"]:
            snap["error"] = session["error"]
        # URL 只对已鉴权会话经本接口透出，绝不入日志
        if include_url and session["url"]:
            snap["url"] = session["url"]
        return snap

    def start_login(self) -> dict:
        st = self.status()
        if not st.get("available"):
            raise TailscaleError(
                "UNAVAILABLE", f"tailscale unavailable: {st.get('reason')}", 503
            )
        if st.get("running"):
            raise TailscaleError("ALREADY_LOGGED_IN", "tailscale already logged in", 409)

        with self._lock:
            session = self._session
            if session is not None and session["state"] not in TERMINAL_STATES:
                return self._snapshot(session)  # 幂等：复用进行中的会话

            cmd = [*self._cfg.cmd_prefix(), self._cfg.binary, f"--socket={self._cfg.socket}", "up"]
            cmd.extend(self._cfg.extra_args.split())
            logger.info("tailscale login: starting up process (mode=%s)", self._cfg.mode)
            try:
                if stopping.is_set():
                    raise TailscaleError("STOPPING", "Service stopping", 503)
                proc = subprocess.Popen(  # noqa: S603
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            except FileNotFoundError as exc:
                raise TailscaleError("CLI_MISSING", f"tailscale cli not found: {exc}", 503) from exc
            session = self._new_session(proc)
            # stderr 排水缓冲：_drain_stderr 线程逐行写入（security-contract-fixes D2）
            session["stderr_tail"] = collections.deque(maxlen=8)
            self._session = session

        reader = threading.Thread(target=self._read_login_output, args=(session,), daemon=True)
        reader.start()
        # stderr 必须持续排水：PIPE 缓冲（~64KB）写满后 `up` 进程阻塞，会话永久 pending
        err_reader = threading.Thread(target=self._drain_stderr, args=(session,), daemon=True)
        err_reader.start()
        return self._snapshot(session)

    def _read_login_output(self, session: dict) -> None:
        """读者线程：逐行解析认证 URL；进程退出后落终态。日志不回显 stdout 内容。"""
        proc = session["proc"]
        assert proc.stdout is not None
        with self._lock:
            if session["state"] == "pending":
                session["state"] = "waiting-url"
        try:
            for line in proc.stdout:
                m = AUTH_URL_RE.search(line)
                if m:
                    with self._lock:
                        if session["state"] in ("pending", "waiting-url"):
                            session["url"] = m.group(0)
                            session["state"] = "url-ready"
                            logger.info("tailscale login: auth url ready")
                    break  # URL 已拿到，不再读（避免后续输出进任何处理路径）
        finally:
            proc.stdout.close()

        try:
            rc = proc.wait(timeout=LOGIN_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            self._finalize(session, error="login timed out")
            return
        if not stopping.is_set():
            self._finalize(session, proc_rc=rc)

    def _drain_stderr(self, session: dict) -> None:
        """stderr 排水线程：解析认证 URL + 写入有界环形缓冲，进程退出后自然结束。

        tailscale up 把「To authenticate, visit: <url>」打到 stderr（stdout 为空，
        实测 v1.106），URL 解析必须在这里做；stdout 读者线程保留作兜底。
        内容零日志（可能含网络拓扑细节），仅 _finalize 取错误尾行用。
        """
        proc = session["proc"]
        stderr = proc.stderr
        if stderr is None:
            return
        try:
            for line in stderr:
                m = AUTH_URL_RE.search(line)
                if m:
                    with self._lock:
                        if session["state"] in ("pending", "waiting-url"):
                            session["url"] = m.group(0)
                            session["state"] = "url-ready"
                            logger.info("tailscale login: auth url ready")
                session["stderr_tail"].append(line.strip()[:300])
        finally:
            try:
                stderr.close()
            except OSError:
                pass

    def _finalize(self, session: dict, *, proc_rc: int | None = None, error: str | None = None) -> None:
        logged_in = False
        with self._lock:
            if session["state"] in TERMINAL_STATES:
                return
            try:
                st = self.status()
            except TailscaleError:
                st = {}
            if st.get("running"):
                session["state"] = "running"
                self._stop_proc(session)
                logger.info("tailscale login: success")
                logged_in = True  # 锁外执行：后续 CLI 调用含多次交互
            else:
                session["state"] = "failed"
                if error is None and proc_rc is not None:
                    # 错误尾行取自排水线程的缓冲（不再直接 read stderr——
                    # 排水线程持有管道且 read 可能阻塞/拿不到数据）
                    stderr = "\n".join(session.get("stderr_tail") or [])
                    error = self._err_tail(stderr) or f"up exited with rc={proc_rc}"
                session["error"] = error or "login failed"
                self._stop_proc(session)
                logger.info("tailscale login: failed (%s)", session["error"])
        if logged_in:
            self._reapply_hostname()
            self._auto_serve()

    def _reapply_hostname(self) -> None:
        """登录成功后重设节点主机名（TAILSCALE_HOSTNAME，默认 icloudpd-x）。

        登录前 entrypoint 设置的 --hostname 会在 up 内部 Start 重置 prefs 时被冲掉，
        节点回落到容器主机名（Docker 随机 ID；Unraid 模板不固定 hostname，必现）。
        external 模式 daemon 属宿主机插件，节点名由宿主管理，此处不动。
        失败仅记日志不影响登录结果。重设后短暂等待 MagicDNS 名生效，保证紧随的
        serve 配置按新名（而非旧随机 ID）注册。
        """
        if self._cfg.mode == "external" or not self._cfg.hostname:
            return
        rc, _, err = self._cli(["set", f"--hostname={self._cfg.hostname}"])
        if rc != 0:
            logger.info(
                "tailscale: 警告：重设节点主机名失败（%s）；tailnet 内可能显示为容器随机 ID",
                self._err_tail(err) or f"rc={rc}",
            )
            return
        logger.info("tailscale: 节点主机名已重设为 %s", self._cfg.hostname)
        for _ in range(5):
            try:
                dns = self.status().get("dns_name") or ""
                if dns.startswith(f"{self._cfg.hostname}."):
                    break
            except TailscaleError:
                pass
            if stopping.wait(0.3):
                return

    def _auto_serve(self) -> None:
        """登录成功后自动开启 serve（entrypoint 只在启动时配置，网页登录路径靠这里补上）。

        未登录时启动阶段的 serve --bg 必然失败，本次登录成功后需重新配置。
        失败仅记日志（tailnet 未开 HTTPS/MagicDNS 等），不影响登录结果。
        """
        if not self._cfg.serve_auto or self._cfg.mode == "external":
            return
        try:
            st = self.status()
            serve = st.get("serve") or {}
            url = str(serve.get("url") or "")
            dns = st.get("dns_name") or ""
            # 主机名变更残留：serve 记录还挂在旧主机名上（如容器曾用随机 ID），
            # 当前 MagicDNS 名访问不到该路由，须 reset 后按现名重配
            stale = bool(serve.get("enabled") and dns and url and dns not in url)
            if st.get("running") and (not serve.get("enabled") or stale):
                if stale:
                    logger.info("tailscale serve: 检测到旧主机名 serve 残留，重配")
                    self.set_serve(False)
                self.set_serve(True)
                logger.info("tailscale serve: login 后自动开启")
        except TailscaleError as exc:
            logger.info("tailscale serve: 自动开启失败（%s），可在 WebUI 手动开启", exc.code)

    @staticmethod
    def _stop_proc(session: dict) -> None:
        proc = session["proc"]
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1)

    def poll_login(self) -> dict:
        with self._lock:
            session = self._session
            if session is None:
                raise TailscaleError("NO_SESSION", "no login session", 404)
            if session["state"] in TERMINAL_STATES:
                return self._snapshot(session)
            if time.monotonic() - session["started_at"] > LOGIN_TIMEOUT_S:
                self._finalize(session, error="login timed out (10 min)")
                return self._snapshot(session)
        # 锁外查 daemon 状态：Running 即成功（up 进程可能仍阻塞，finalize 内终止）
        st = self.status()
        if st.get("running"):
            self._finalize(session)
        return self._snapshot(session)

    # ---------- 登出 / serve ----------

    def logout(self) -> dict:
        st = self.status()
        if not st.get("available"):
            raise TailscaleError("UNAVAILABLE", f"tailscale unavailable: {st.get('reason')}", 503)
        if not st.get("running"):
            raise TailscaleError("NOT_LOGGED_IN", "tailscale not logged in", 409)

        rc, out, err = self._cli(["logout"])
        if rc != 0:
            raise TailscaleError("UPSTREAM_ERROR", self._err_tail(err) or "logout failed", 502)
        logger.info("tailscale: logged out")
        return {"status": "logged_out"}

    def set_serve(self, enabled: bool) -> dict:
        if self._cfg.mode == "external":
            # D5 补充：serve 代理目标是宿主机 daemon 的 127.0.0.1，非本容器
            raise TailscaleError(
                "UNSUPPORTED_IN_EXTERNAL_MODE",
                "serve management requires builtin mode (daemon runs on host in external mode)",
                409,
            )
        st = self.status()
        if not st.get("available"):
            raise TailscaleError("UNAVAILABLE", f"tailscale unavailable: {st.get('reason')}", 503)
        if not st.get("running"):
            raise TailscaleError("NOT_LOGGED_IN", "tailscale not logged in", 409)

        args = (
            ["serve", "--bg", f"http://127.0.0.1:{self._cfg.serve_port}"]
            if enabled
            else ["serve", "reset"]
        )
        rc, out, err = self._cli(args)
        if rc != 0:
            raise TailscaleError(
                "UPSTREAM_ERROR", self._err_tail(err) or "serve command failed", 502
            )
        logger.info("tailscale serve: %s", "enabled" if enabled else "disabled")
        return {"status": "serve_enabled" if enabled else "serve_disabled"}
