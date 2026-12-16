"""REST API 应用（spec §12）：全部端点 + 统一错误结构 + SSE + 健康检查。"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import queue
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial

from fastapi import FastAPI, Query, Request, Response
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse

from backend.app.adapters.base import AdapterError, AuthRequiredError
from backend.app.api.admin_mfa import (
    AdminMfa,
    creation_options_json,
    otpauth_uri,
    request_options_json,
    webauthn_context_from_request,
)
from backend.app.api.security import (
    SESSION_COOKIE,
    AdminSessionManager,
    ApiError,
    apply_csrf_cookie,
    apply_session_cookie,
    clear_session_cookie,
    error_response,
)
from backend.app.channel.control import TelegramControl, TelegramControlError
from backend.app.channel.telegram import mask_token
from backend.app.service import ServiceContainer
from backend.app.tailscale import TailscaleConfig, TailscaleError, TailscaleService

logger = logging.getLogger(__name__)


def adapter_api_call(fn, *args):  # noqa: ANN001, ANN002
    """Adapter 异常 → 统一 API 错误结构：认证类 401，其余上游错误 502。"""
    try:
        return fn(*args)
    except AuthRequiredError as exc:
        raise ApiError(401, exc.code, exc.message) from exc
    except AdapterError as exc:
        raise ApiError(502, exc.code, exc.message) from exc


class LoginBody(BaseModel):
    password: str
    code: str | None = None  # TOTP 已启用时必填（6 位动态码）


class ChangePasswordBody(BaseModel):
    old_password: str
    new_password: str = Field(min_length=1)


class PasskeyRegisterBody(BaseModel):
    state_key: str
    response: dict


class PasskeyDeleteBody(BaseModel):
    id: str


class PasskeyRenameBody(BaseModel):
    id: str
    label: str = Field(min_length=1, max_length=60)


class PasskeyLoginBody(BaseModel):
    state_key: str
    response: dict


class MfaBody(BaseModel):
    code: str = Field(min_length=4, max_length=10)
    device_id: int | None = None  # 提供时走短信路径（validate_2fa_code_sms）
    account_id: int | None = None  # 多账号：指定账号会话；缺省主账号


class SmsBody(BaseModel):
    device_id: int
    account_id: int | None = None


class TwoSaSendBody(BaseModel):
    device: dict
    account_id: int | None = None


class TwoSaBody(TwoSaSendBody):
    code: str = Field(min_length=4, max_length=10)


class AddAccountBody(BaseModel):
    username: str
    password: str = ""
    domain: str = "com"


class AccountIcloudBody(BaseModel):
    password: str = ""
    domain: str = "com"
    username: str | None = None  # 提供时可修正账号名（重新派生 opaque key）


class ServeBody(BaseModel):
    enabled: bool


class TelegramConfigBody(BaseModel):
    """PUT /telegram/config：chat_ids 全量覆盖；token 可选（design D2 修订版）——
    已配置且空/缺省 = 保持现有 token 仅更新 chat_ids；未配置且空 = 422。"""

    token: str | None = None
    chat_ids: list[int] = Field(default_factory=list)


class TelegramTestBody(BaseModel):
    chat_id: int | None = None  # 缺省 → 向全部 allowed chat 发送


class TelegramPendingActionBody(BaseModel):
    action: str  # "allow" | "deny"


def _mask_username(username: str) -> str:
    """Apple ID 脱敏展示名：j***@icloud.com。明文不入库/日志。"""
    if "@" in username:
        local, _, domain = username.partition("@")
        head = local[:1] if local else "*"
        return f"{head}***@{domain}"
    return f"{username[:1]}***" if username else "account"


def _account_run_evaluations(container: ServiceContainer, account_id: int) -> list:
    """账号的运行级评估：选中范围内每个库的最新一次扫描（有运行才评估）。

    备份范围多库语义：账号完成判定 = 各选中库评估的 AND 合并；
    从未扫描的账号 → evaluate(None)（诚实"未开始"）。
    """
    runtime = container.account_runtimes[account_id]
    config = container.get_scope_config(account_id)
    from backend.app.domain.backup_scope import scope_targets

    evaluations = []
    for target in scope_targets(config):
        pointers = runtime.library_runs.get(target.external_library_id)
        if pointers and pointers["last_scan_run_id"] is not None:
            evaluations.append(
                container.evaluator.evaluate(
                    pointers["last_scan_run_id"],
                    confirmation_run_id=pointers["confirmation_run_id"],
                )
            )
    if not evaluations:
        evaluations.append(container.evaluator.evaluate(None))
    return evaluations


def _merge_evaluations(evaluations: list, all_complete_label: str = "全部账号已验证") -> dict:
    """多运行聚合完成判定：分母求和、布尔因子 AND（诚实聚合，绝不取最优）。

    用于多账号聚合与单账号多库聚合（同一套语义）；单运行与旧版逐字段一致。
    """
    if len(evaluations) == 1:
        return evaluations[0].summary()

    def _sum(attr: str) -> int:
        return sum(getattr(e, attr) for e in evaluations)

    factors = {}
    for key in (
        "missing_components", "missing_assets", "missing_resources",
        "unresolved_tasks", "failed_tasks", "waiting_retry",
        "corrupted_resources", "insufficiently_verified_resources",
    ):
        factors[key] = _sum(key)
    factors["coverage_ok"] = all(e.coverage_ok for e in evaluations)
    factors["validation_passed"] = all(e.validation_passed for e in evaluations)
    factors["waiting_auth"] = any(e.waiting_auth for e in evaluations)
    confirms = [e.confirmation_scan_matches for e in evaluations]
    factors["confirmation_scan_matches"] = (
        None if any(c is None for c in confirms) else all(bool(c) for c in confirms)
    )

    all_complete = all(e.complete for e in evaluations)
    incomplete_labels = [e.state_label for e in evaluations if not e.complete]
    return {
        "complete": all_complete,
        "state_label": (
            all_complete_label if all_complete
            else (incomplete_labels[0] if incomplete_labels else "覆盖不确定")
        ),
        "asset_rate": (
            None if _sum("asset_denominator") == 0
            else round(_sum("asset_complete") / _sum("asset_denominator"), 4)
        ),
        "resource_rate": (
            None if _sum("resource_denominator") == 0
            else round(_sum("resource_complete") / _sum("resource_denominator"), 4)
        ),
        "asset_complete": _sum("asset_complete"),
        "resource_complete": _sum("resource_complete"),
        "denominators": {
            "assets": _sum("asset_denominator"),
            "resources": _sum("resource_denominator"),
        },
        "byte_progress": {
            "bytes": _sum("byte_progress_bytes"),
            "expected_bytes": _sum("byte_expected_bytes"),
            "known_resources": _sum("byte_known_resources"),
            "unknown_resources": _sum("byte_unknown_resources"),
        },
        "factors": factors,
        "empty_library": all(e.empty_library for e in evaluations),
        "zero_required_tracked": any(e.zero_required_tracked for e in evaluations),
        "problems": [p for e in evaluations for p in e.problems],
    }


def _account_completion_payload_from(
    container: ServiceContainer, account_id: int, evaluations: list
) -> dict:
    runtime = container.account_runtimes[account_id]
    # 多库全完成标签：范围清单 + 最晚时间点 + 校验等级（诚实范围表述）
    label = "全部账号已验证"
    if len(evaluations) > 1:
        finished = [e.scan_finished_at for e in evaluations if e.scan_finished_at]
        level = getattr(evaluations[0], "min_verify_level", None)
        when = max(finished).isoformat() if finished else None
        parts = ["范围：当前备份范围"]
        if when:
            parts.append(f"时间点：{when}")
        if level:
            parts.append(f"校验等级：{level}")
        label = f"已验证备份（{'；'.join(parts)}）"
    return {
        "account_id": account_id,
        "display_name": runtime.display_name,
        "completion": _merge_evaluations(evaluations, all_complete_label=label),
    }


def _aggregate_from_run_evaluations(
    container: ServiceContainer, run_evals_by_account: dict[int, list]
) -> dict:
    """多账号聚合完成判定：全部 (账号, 选中库) 运行级评估 AND 合并（诚实聚合）。"""
    evaluations: list = []
    labels: list[str] = []
    multi_account = len(run_evals_by_account) > 1
    for run_evals in run_evals_by_account.values():
        evaluations.extend(run_evals)
        if multi_account:
            for e in run_evals:
                if not e.complete:
                    labels.append(e.state_label)
    if not evaluations:
        return container.evaluator.evaluate(None).summary()
    summary = _merge_evaluations(evaluations)
    # 多账号聚合标签：全部完成 → "全部账号已验证"，否则取首个未完成账号的标签
    if multi_account and labels:
        summary["state_label"] = labels[0]
    return summary


class CompletionSnapshotCache:
    """仪表盘完成判定的读缓存（刷新页面 ≠ 扫描，展示数据不必每次重算）。

    - 失效：EventHub 数据版本号（任务终态 / 扫描 / 计划事件）或扫描指针变化时重算；
    - 兜底：max_age 秒内至少重算一次，覆盖未发事件的状态变更（如后台校验、scrub）；
    - 单飞：计算期间持锁，并发的多次刷新只算一次。
    """

    def __init__(self, container: ServiceContainer, max_age: float = 5.0) -> None:
        self._container = container
        self._max_age = max_age
        self._lock = threading.Lock()
        self._key: tuple | None = None
        self._computed_at = 0.0
        self._aggregate: dict = {}
        self._accounts: list[dict] = []

    def _current_key(self) -> tuple:
        c = self._container
        return (
            c.hub.state_version,
            c.last_scan_run_id,
            c.confirmation_run_id,
            tuple(c.account_order),
        )

    def _compute(self) -> tuple[dict, list[dict]]:
        c = self._container
        run_evals_by_account = {aid: _account_run_evaluations(c, aid) for aid in c.account_order}
        accounts = [
            _account_completion_payload_from(c, aid, run_evals_by_account[aid]) for aid in c.account_order
        ]
        return _aggregate_from_run_evaluations(c, run_evals_by_account), accounts

    def get(self) -> tuple[dict, list[dict]]:
        """返回 (聚合完成判定, 逐账号进度)；均为副本，调用方可自由修改。"""
        key = self._current_key()
        with self._lock:
            fresh = (
                self._key == key
                and time.monotonic() - self._computed_at < self._max_age
            )
            if not fresh:
                self._aggregate, self._accounts = self._compute()
                self._key, self._computed_at = key, time.monotonic()
            return copy.deepcopy(self._aggregate), copy.deepcopy(self._accounts)


def _read_worker_count(container: ServiceContainer) -> int:
    """读取 download_workers 设置（缺省 3；落库为 JSON 编码）。"""
    from backend.app.persistence.models import Setting

    try:
        with container.session_factory() as session:
            row = session.get(Setting, "download_workers")
            if row is not None:
                return max(1, min(3, int(json.loads(row.value))))
    except (TypeError, ValueError):
        pass
    return 3


def create_app(
    container: ServiceContainer,
    config_dir: str | None = None,
    tailscale_service: TailscaleService | None = None,
    telegram_control: TelegramControl | None = None,
) -> FastAPI:
    sessions = AdminSessionManager(config_dir=config_dir or os.environ.get("CONFIG_DIR"))
    # 管理员 MFA：TOTP + 通行密钥（复用 sessions 的加密 SecretStore；无 store 时仅内存）
    mfa = AdminMfa(sessions._secrets)
    # Telegram 控制面：外部传入（main.py，扇出线程同源）或内部新建（测试/API-only）。
    # store 必须与 sessions 共享同一 SecretStore 实例——多个实例各自持有内存快照，
    # 交叉写入会相互覆盖整份 secrets.json。
    if telegram_control is None:
        telegram_control = TelegramControl(
            container,
            config_dir=config_dir or os.environ.get("CONFIG_DIR"),
            store=sessions._secrets,
        )
    else:
        telegram_control.set_store(sessions._secrets)
    completion_cache = CompletionSnapshotCache(container)
    # Tailscale 管理服务：默认从环境读取（entrypoint 探测后的生效模式经 TS_EFFECTIVE_MODE 传入）
    ts = tailscale_service if tailscale_service is not None else TailscaleService(
        TailscaleConfig.from_env()
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # 等待 adapter 后台会话恢复离开 CONNECTING（上限 60s），避免 worker
        # 首任务撞上未就绪 adapter 被标 AUTH_REQUIRED 冻结全队列
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not container.adapter_ready():
            await asyncio.sleep(0.5)
        recovery = container.recover()
        logger.info("startup recovery: %s", recovery)
        container.start_workers(worker_count=_read_worker_count(container))
        yield
        container.stop_workers()

    app = FastAPI(title="icloudpd-x", version="0.1.0", lifespan=lifespan)
    app.state.admin_mfa = mfa  # 测试与诊断可直达 MFA 状态
    app.state.telegram = telegram_control  # 测试可注入 fake transport 驱动全链路

    # ---------- 中间件：请求 ID + 统一错误 ----------

    @app.middleware("http")
    async def error_middleware(request: Request, call_next):
        request_id = uuid.uuid4().hex[:12]
        try:
            response = await call_next(request)
        except ApiError as exc:
            return error_response(exc.status_code, exc.code, exc.message, request_id)
        except Exception:  # noqa: BLE001
            logger.exception("unhandled error on %s", request.url.path)
            return error_response(500, "INTERNAL", "internal error", request_id)
        response.headers["X-Request-Id"] = request_id
        return response

    # ---------- 认证依赖 ----------

    def require_admin(request: Request) -> None:
        token = request.cookies.get(SESSION_COOKIE)
        if not sessions.validate(token):
            raise ApiError(401, "UNAUTHORIZED", "admin login required")
        # PUT 纳入 CSRF 校验（telegram-webui-channel design D5）：全站 PUT 路由
        # （telegram config / scope / storage-layout / fs rename）同受防护
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            csrf = request.headers.get("X-CSRF-Token")
            if not sessions.validate_csrf(csrf):
                raise ApiError(403, "CSRF", "csrf token missing or invalid")

    # ---------- 健康检查（等待 2FA/限流/失败任务不误判，spec §13）----------

    @app.get("/health/live")
    def health_live() -> dict:
        return {"status": "alive", "time": datetime.now(UTC).isoformat()}

    @app.get("/health/ready")
    def health_ready() -> dict:
        from sqlalchemy import text

        try:
            with container.session_factory() as session:
                session.execute(text("SELECT 1"))
            db_ok = True
        except Exception:  # noqa: BLE001
            db_ok = False
        return {"status": "ready" if db_ok else "degraded", "database": db_ok}

    # ---------- 认证 ----------

    @app.post("/api/v1/auth/login")
    def auth_login(body: LoginBody, request: Request, response: Response) -> dict:
        client_key = request.client.host if request.client else "unknown"
        # 通行密钥 ≥1 把 → 密码登录整体禁用（免密 passkey 是唯一入口）
        if mfa.password_login_disabled():
            raise ApiError(403, "PASSWORD_DISABLED", "password login disabled; use passkey")
        result = sessions.login(body.password, client_key)
        if result is None:
            raise ApiError(401, "BAD_CREDENTIALS", "invalid password")
        # 密码正确但已启用 TOTP：必须附有效动态码（无效码计入限速）
        if mfa.totp_enabled():
            secret = sessions._secrets.get(mfa.KEY_TOTP)
            if not body.code:
                raise ApiError(401, "TOTP_REQUIRED", "totp code required")
            if not mfa.verify_code(secret, body.code):
                sessions.rate_limiter.record_failure(client_key)
                raise ApiError(401, "TOTP_INVALID", "invalid totp code")
        token, csrf = result
        apply_session_cookie(response, token)
        apply_csrf_cookie(response, csrf)
        return {"status": "authenticated", "csrf_token": csrf}

    @app.post("/api/v1/auth/logout")
    def auth_logout(response: Response) -> dict:
        sessions.logout()
        clear_session_cookie(response)
        return {"status": "logged_out"}

    @app.get("/api/v1/auth/csrf")
    def auth_csrf(request: Request, response: Response) -> dict:
        """页面刷新后凭会话 cookie 重新取 CSRF token（api.ts 启动时引导）。"""
        require_admin(request)
        response.headers["Cache-Control"] = "no-store"
        return {"csrf_token": sessions.current_csrf_token()}

    @app.get("/api/v1/auth/setup-required")
    def auth_setup_required() -> dict:
        # tailscale_supported：非 Docker 部署时前端隐藏「远程访问」导航与路由
        from backend.app.tailscale.service import in_container

        return {
            "setup_required": not sessions.has_password(),
            "tailscale_supported": in_container(),
            # 登录页据此渲染：注册过通行密钥后密码登录整体禁用
            "password_login_disabled": mfa.password_login_disabled(),
        }

    @app.post("/api/v1/auth/setup")
    def auth_setup(body: LoginBody, response: Response) -> dict:
        if sessions.has_password():
            raise ApiError(409, "ALREADY_CONFIGURED", "admin password already set")
        sessions.set_password(body.password)
        result = sessions.login(body.password, "setup")
        token, csrf = result
        apply_session_cookie(response, token)
        apply_csrf_cookie(response, csrf)
        return {"status": "configured", "csrf_token": csrf}

    @app.post("/api/v1/auth/change-password")
    def auth_change_password(body: ChangePasswordBody, request: Request) -> dict:
        """管理员修改密码：验旧密码 → 设新密码 → 作废全部会话（需重新登录）。"""
        require_admin(request)
        if not sessions.change_password(body.old_password, body.new_password):
            raise ApiError(401, "BAD_CREDENTIALS", "old password incorrect")
        return {"status": "changed"}

    # ---------- 管理员 MFA：TOTP 2FA + 通行密钥（admin_mfa.py） ----------
    # 策略（2026-12 用户确认）：TOTP 可选启用；通行密钥注册 ≥1 把即禁用密码登录，
    # 删最后一把自动恢复；无任何重置路径，因素全丢 = 清空 config_dir 重建。

    @app.get("/api/v1/auth/mfa")
    def auth_mfa_status(request: Request) -> dict:
        require_admin(request)
        return {
            "totp_enabled": mfa.totp_enabled(),
            "passkeys": mfa.passkeys(),
            "password_login_disabled": mfa.password_login_disabled(),
        }

    @app.post("/api/v1/auth/totp/setup")
    def auth_totp_setup(request: Request) -> dict:
        """生成待确认 secret（未启用）；前端展示 otpauth URI/二维码 + 手动录入密文。"""
        require_admin(request)
        secret = mfa.totp_setup()
        return {"secret": secret, "otpauth_uri": otpauth_uri(secret)}

    @app.post("/api/v1/auth/totp/confirm")
    def auth_totp_confirm(body: MfaBody, request: Request) -> dict:
        require_admin(request)
        if not mfa.totp_confirm(body.code):
            raise ApiError(401, "TOTP_INVALID", "invalid totp code")
        return {"status": "totp_enabled"}

    @app.post("/api/v1/auth/totp/disable")
    def auth_totp_disable(body: MfaBody, request: Request) -> dict:
        require_admin(request)
        if not mfa.totp_disable(body.code):
            raise ApiError(401, "TOTP_INVALID", "invalid totp code")
        return {"status": "totp_disabled"}

    @app.post("/api/v1/auth/passkeys/register/options")
    def auth_passkey_register_options(request: Request) -> dict:
        require_admin(request)
        rp_id, origin = webauthn_context_from_request(request)
        options, state_key = mfa.passkey_register_begin(rp_id, origin)
        return {"options": creation_options_json(options), "state_key": state_key}

    @app.post("/api/v1/auth/passkeys/register")
    def auth_passkey_register(body: PasskeyRegisterBody, request: Request) -> dict:
        require_admin(request)
        rp_id, origin = webauthn_context_from_request(request)
        try:
            mfa.passkey_register_complete(body.state_key, body.response, rp_id, origin)
        except ValueError as exc:
            raise ApiError(400, "PASSKEY_STATE", str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 —— fido2 校验失败统一 400
            raise ApiError(400, "PASSKEY_INVALID", f"registration rejected: {exc}") from exc
        return {"status": "registered", "password_login_disabled": mfa.password_login_disabled()}

    @app.post("/api/v1/auth/passkeys/delete")
    def auth_passkey_delete(body: PasskeyDeleteBody, request: Request) -> dict:
        require_admin(request)
        if not mfa.passkey_delete(body.id):
            raise ApiError(404, "PASSKEY_NOT_FOUND", "unknown credential id")
        return {
            "status": "deleted",
            "password_login_disabled": mfa.password_login_disabled(),
        }

    @app.post("/api/v1/auth/passkeys/rename")
    def auth_passkey_rename(body: PasskeyRenameBody, request: Request) -> dict:
        """重命名通行密钥备注（纯展示标签）。"""
        require_admin(request)
        if not mfa.passkey_rename(body.id, body.label):
            raise ApiError(404, "PASSKEY_NOT_FOUND", "unknown credential id")
        return {"status": "renamed"}

    @app.get("/api/v1/auth/passkey/login-options")
    def auth_passkey_login_options(request: Request, response: Response) -> dict:
        """公开端点：登录页发起通行密钥断言。未注册任何 passkey 时返回 404。"""
        rp_id, origin = webauthn_context_from_request(request)
        try:
            options, state_key = mfa.passkey_auth_begin(rp_id, origin)
        except ValueError:
            raise ApiError(404, "NO_PASSKEY", "no passkey registered") from None
        response.headers["Cache-Control"] = "no-store"
        return {"options": request_options_json(options), "state_key": state_key}

    @app.post("/api/v1/auth/passkey/login")
    def auth_passkey_login(body: PasskeyLoginBody, request: Request, response: Response) -> dict:
        """公开端点：验证断言 → 发会话。失败计入登录限速。"""
        client_key = request.client.host if request.client else "unknown"
        if sessions.rate_limiter.is_blocked(client_key):
            raise ApiError(429, "RATE_LIMITED", "too many failed logins; try later")
        rp_id, origin = webauthn_context_from_request(request)
        try:
            ok = mfa.passkey_auth_complete(body.state_key, body.response, rp_id, origin)
        except Exception:  # noqa: BLE001 —— 断言无效不区分原因（防探测）
            ok = False
        if not ok:
            sessions.rate_limiter.record_failure(client_key)
            raise ApiError(401, "BAD_CREDENTIALS", "passkey assertion failed")
        token, csrf = sessions.issue_session()
        apply_session_cookie(response, token)
        apply_csrf_cookie(response, csrf)
        return {"status": "authenticated", "csrf_token": csrf}

    def account_adapter(account_id: int | None):
        """多账号路由：按 account_id 取账号适配器；None/未知 → 容器默认（主账号）。"""
        runtime = container.runtime_for(account_id)
        if runtime is None or runtime.adapter is None:
            return container.adapter, None
        return runtime.adapter, runtime

    def account_payload(runtime) -> dict:
        adapter = runtime.adapter or container.adapter
        payload: dict = {
            "account_id": runtime.account_id,
            "display_name": runtime.display_name,
            "auth_state": adapter.auth_state(),
        }
        auth_next = getattr(adapter, "auth_next", None)
        if auth_next is not None:
            payload["next"] = auth_next()
        login_error_code = getattr(adapter, "login_error_code", None)
        if callable(login_error_code):
            code = login_error_code()
            if code:
                payload["login_error_code"] = code
        return payload

    @app.get("/api/v1/accounts")
    def list_accounts(request: Request) -> dict:
        """多账号清单：每账号认证状态与下一步引导（脱敏，无 Apple ID 明文）。"""
        require_admin(request)
        runtimes = [container.account_runtimes[a] for a in container.account_order]
        return {
            "accounts": [account_payload(rt) for rt in runtimes],
            "adapter": container.adapter_kind,
        }

    @app.post("/api/v1/accounts", status_code=201)
    def add_account(request: Request, body: AddAccountBody) -> dict:
        """注册新 Apple 账号并立即发起登录（密码写入该账号受限文件，0600）。"""
        require_admin(request)
        username = body.username.strip()
        if not username:
            raise ApiError(400, "VALIDATION", "username required")
        domain = body.domain.strip().lower() or "com"
        if domain not in ("com", "cn"):
            raise ApiError(400, "VALIDATION", "domain must be 'com' or 'cn'")
        # opaque key：单向摘要，绝不存明文 Apple ID（与 account 模型约定一致）
        import hashlib as _hashlib

        account_key = _hashlib.sha256(f"{username.lower()}:{domain}".encode()).hexdigest()[:16]
        display_name = _mask_username(username)
        account_id = container.add_or_bind_account(account_key, display_name)
        runtime = container.runtime_for(account_id)
        adapter, _rt = account_adapter(account_id)
        if body.password:
            store = getattr(adapter, "store_password", None)
            if store is None:
                raise ApiError(400, "UNSUPPORTED", "adapter does not accept a password")
            store(body.password)
        next_step = adapter_api_call(partial(adapter.begin_login, domain=domain), username)
        return {
            "account_id": account_id,
            "status": adapter.auth_state(),
            "next": next_step,
            "adapter": container.adapter_kind,
            "display_name": runtime.display_name if runtime else display_name,
        }

    @app.post("/api/v1/accounts/{account_id}/icloud")
    def account_icloud_start(request: Request, account_id: int, body: AccountIcloudBody) -> dict:
        """对既有账号发起（重新）登录：密码写入该账号受限文件后走 begin_login。"""
        require_admin(request)
        runtime = container.runtime_for(account_id)
        if runtime is None:
            raise ApiError(404, "NOT_FOUND", "account not found")
        adapter, _rt = account_adapter(account_id)
        domain = body.domain.strip().lower() or "com"
        if domain not in ("com", "cn"):
            raise ApiError(400, "VALIDATION", "domain must be 'com' or 'cn'")
        if body.password:
            store = getattr(adapter, "store_password", None)
            if store is None:
                raise ApiError(400, "UNSUPPORTED", "adapter does not accept a password")
            store(body.password)
        username = body.username or runtime.display_name or "user"
        next_step = adapter_api_call(partial(adapter.begin_login, domain=domain), username)
        return {
            "account_id": account_id,
            "status": adapter.auth_state(),
            "next": next_step,
            "adapter": container.adapter_kind,
        }

    # ---------- 备份范围（按库 / 相簿选择） ----------

    def _scope_runtime(account_id: int | None):
        runtime = container.runtime_for(account_id)
        if runtime is None:
            raise ApiError(404, "NOT_FOUND", "account not found")
        return runtime

    @app.get("/api/v1/scope/options")
    def scope_options(request: Request, account_id: int | None = None) -> dict:
        """范围菜单：可枚举的库 / 相簿 + 当前选择（脱敏，无凭据）。"""
        require_admin(request)
        runtime = _scope_runtime(account_id)
        adapter = runtime.adapter or container.adapter
        options_getter = getattr(adapter, "list_scope_options", None)
        if options_getter is None:
            raise ApiError(409, "ADAPTER_UNSUPPORTED", "adapter does not support scope enumeration")
        try:
            options = options_getter()
        except Exception as exc:  # noqa: BLE001 —— 整体枚举失败也要给出可用菜单
            options = [
                {
                    "route": "library",
                    "label": "个人图库（全部照片）",
                    "scope": "personal",
                    "supported": True,
                },
                {
                    "route": "unknown",
                    "label": "枚举失败",
                    "scope": "unknown",
                    "supported": False,
                    "detail": f"{type(exc).__name__}",
                },
            ]
        return {
            "account_id": runtime.account_id,
            "options": options,
            "current": container.get_scope_config(runtime.account_id),
        }

    @app.get("/api/v1/scope")
    def get_scope(request: Request, account_id: int | None = None) -> dict:
        require_admin(request)
        runtime = _scope_runtime(account_id)
        return {
            "account_id": runtime.account_id,
            "config": container.get_scope_config(runtime.account_id),
        }

    @app.get("/api/v1/storage-layout")
    def get_storage_layout(request: Request, account_id: int | None = None) -> dict:
        """备份目录布局：个人/共享目录的绝对路径 + 目录结构。"""
        require_admin(request)
        runtime = _scope_runtime(account_id)
        layout = container.get_layout_config(runtime.account_id)
        return {
            "account_id": runtime.account_id,
            "personal_dir": layout["personal_dir"],
            "shared_dir": layout["shared_dir"],
            "dir_structure": layout["dir_structure"],
            "dir_template": layout.get("dir_template", ""),
        }

    @app.put("/api/v1/storage-layout")
    def update_storage_layout(request: Request, body: dict) -> dict:
        """保存备份目录布局（绝对路径，来自目录浏览器）。存量文件不动。

        目录真正变化时同样清空下载计划（新下载将按新目录重建）；
        配置未变化则不做任何动作，也无需重新扫描。
        """
        require_admin(request)
        runtime = _scope_runtime(body.get("account_id"))
        before = container.get_layout_config(runtime.account_id)
        config = container.set_layout_config(
            runtime.account_id,
            {
                "personal_dir": body.get("personal_dir"),
                "shared_dir": body.get("shared_dir"),
                "dir_structure": body.get("dir_structure"),
                "dir_template": body.get("dir_template"),
            },
        )
        public = {k: v for k, v in config.items() if not k.endswith("_root_id")}
        changed = any(before.get(k) != public.get(k) for k in public)
        # 计划清空：让剩余下载按新目录重建（已 VERIFIED 的不动，存量文件不重下）
        cancelled = container.cancel_pending_tasks(runtime.account_id) if changed else 0
        return {
            "account_id": runtime.account_id,
            "config": public,
            "requires_rescan": False,
            "plan_cancelled": cancelled,
        }

    @app.get("/api/v1/fs/browse")
    def fs_browse(request: Request, path: str | None = Query(None)) -> dict:
        """服务端目录浏览（自托管目录选择器）：列出给定目录下的子目录。

        仅管理员可用；只列目录名，绝不读取文件内容。默认起点：备份根目录。
        """
        require_admin(request)
        from pathlib import Path as _Path

        start = _Path(path) if path else _Path(container.storage_root_path)
        if not start.is_absolute():
            raise ApiError(400, "VALIDATION", "path must be absolute")
        start = start.resolve()
        if not start.is_dir():
            raise ApiError(404, "NOT_FOUND", "directory does not exist")
        entries = []
        try:
            for child in sorted(start.iterdir(), key=lambda p: p.name):
                if child.is_dir() and not child.name.startswith("."):
                    entries.append({"name": child.name, "path": str(child)})
        except PermissionError:
            pass
        return {
            "path": str(start),
            "parent": str(start.parent) if start.parent != start else None,
            "entries": entries[:500],
        }

    def _fs_safe_name(name: str | None) -> str:
        """校验目录浏览器传入的新目录名：禁止路径分隔符与相对引用，防止越出浏览范围。"""
        clean = (name or "").strip()
        if not clean or clean in {".", ".."} or "/" in clean or "\\" in clean or "\x00" in clean:
            raise ApiError(400, "VALIDATION", "invalid directory name")
        return clean

    @app.post("/api/v1/fs/mkdir")
    def fs_mkdir(request: Request, body: dict) -> dict:
        """目录浏览器内新建子目录。仅管理员；只创建目录，不写文件。"""
        require_admin(request)
        from pathlib import Path as _Path

        target = _Path(body.get("path") or "")
        if not target.is_absolute():
            raise ApiError(400, "VALIDATION", "path must be absolute")
        target = (target / _fs_safe_name(body.get("name"))).resolve()
        if target.exists():
            raise ApiError(409, "CONFLICT", "directory already exists")
        try:
            target.mkdir(parents=False)
        except FileNotFoundError as exc:
            raise ApiError(404, "NOT_FOUND", "parent directory does not exist") from exc
        except PermissionError as exc:
            raise ApiError(403, "FORBIDDEN", "permission denied") from exc
        return {"path": str(target), "name": target.name}

    @app.put("/api/v1/fs/rename")
    def fs_rename(request: Request, body: dict) -> dict:
        """目录浏览器内重命名子目录（仅改目录名，不移动位置）。仅管理员。"""
        require_admin(request)
        from pathlib import Path as _Path

        target = _Path(body.get("path") or "")
        if not target.is_absolute():
            raise ApiError(400, "VALIDATION", "path must be absolute")
        target = target.resolve()
        if not target.is_dir():
            raise ApiError(404, "NOT_FOUND", "directory does not exist")
        dest = target.with_name(_fs_safe_name(body.get("name")))
        if dest.exists():
            raise ApiError(409, "CONFLICT", "directory already exists")
        try:
            target.rename(dest)
        except PermissionError as exc:
            raise ApiError(403, "FORBIDDEN", "permission denied") from exc
        return {"path": str(dest), "name": dest.name}

    @app.put("/api/v1/scope")
    def update_scope(request: Request, body: dict) -> dict:
        """保存范围配置。

        配置真正变化时：清空该账号整个下载计划（旧计划按旧范围排队，不再可信），
        重新扫描 + 开始同步后按新范围重建；配置未变化则不做任何动作。
        未选中库的已下载文件在重新扫描后标记为范围外（不删除）。
        """
        require_admin(request)
        runtime = _scope_runtime(body.get("account_id"))
        incoming = {
            "personal_mode": body.get("personal_mode", "all"),
            "personal_albums": body.get("personal_albums", []),
            "shared_libraries": body.get("shared_libraries", []),
        }
        # 空范围拒绝：一个库都不选的"备份"是撒谎（诚实原则）
        from backend.app.domain.backup_scope import scope_targets as _scope_targets

        if not _scope_targets(incoming):
            raise ApiError(
                400,
                "VALIDATION",
                "backup scope is empty: select at least one library (personal or shared)",
            )
        before = container.get_scope_config(runtime.account_id)
        config = container.set_scope_config(runtime.account_id, incoming)
        changed = config != before
        # 计划清空：旧范围入队的任务会被 worker 照常下载，与用户意图矛盾
        cancelled = container.cancel_pending_tasks(runtime.account_id) if changed else 0
        return {
            "account_id": runtime.account_id,
            "config": config,
            "requires_rescan": changed,
            "plan_cancelled": cancelled,
            "cancelled_out_of_scope_tasks": cancelled,
        }

    @app.post("/api/v1/auth/icloud")
    def auth_icloud_start(request: Request, body: dict) -> dict:
        require_admin(request)
        username = str(body.get("username", "")).strip()
        if not username:
            raise ApiError(400, "VALIDATION", "username required")
        # domain: "com"（国际）| "cn"（云上贵州中国区），缺省 "com"
        domain = str(body.get("domain", "com")).strip().lower() or "com"
        if domain not in ("com", "cn"):
            raise ApiError(400, "VALIDATION", "domain must be 'com' or 'cn'")
        # 多账号：body.account_id 指定账号；缺省主账号（旧调用方兼容）
        adapter, runtime = account_adapter(
            int(body["account_id"]) if body.get("account_id") is not None else None
        )
        # Apple ID 密码：登录表单提供时写入受限文件（0600），真实适配器经 provider 读取；
        # 绝不入日志/响应。fake 适配器也实现 no-op store_password，演示流程同样可走。
        password = str(body.get("password", ""))
        if password:
            store = getattr(adapter, "store_password", None)
            if store is None:
                raise ApiError(400, "UNSUPPORTED", "adapter does not accept a password")
            store(password)
        next_step = adapter_api_call(partial(adapter.begin_login, domain=domain), username)
        # 多账号：主账号未绑定身份时以此处 Apple ID 绑定（保留会话，避免拆双适配器）
        if runtime is not None:
            import hashlib as _hashlib

            _key = _hashlib.sha256(f"{username.lower()}:{domain}".encode()).hexdigest()[:16]
            container.bind_primary_account(_key, _mask_username(username))
        return {
            "status": adapter.auth_state(),
            "next": next_step,
            "account_id": runtime.account_id if runtime else container.account_id,
            # 适配器种类诚实披露：fake=模拟库（演示），real=真实 iCloud，unavailable=依赖缺失
            "adapter": container.adapter_kind,
        }

    def _resume_after_auth(adapter: object) -> None:
        """认证成功后解冻队列：AUTH_REQUIRED 任务放回 PENDING（僵尸标记清除）。"""
        try:
            resumed = container.queue.reset_auth_required()
            if resumed:
                logger.info("auth restored; resumed %d AUTH_REQUIRED tasks", resumed)
        except Exception:  # noqa: BLE001 —— 解冻失败不应回滚认证本身
            logger.exception("resuming AUTH_REQUIRED tasks after auth failed")

    @app.post("/api/v1/auth/mfa")
    def auth_mfa(request: Request, body: MfaBody) -> dict:
        require_admin(request)
        adapter, _runtime = account_adapter(body.account_id)
        # 验证码只在内存中流转，绝不入日志/响应明文回显（T19）
        if body.device_id is not None:
            # 短信路径：validate_2fa_code_sms(device_id, code)
            submit_sms = getattr(adapter, "submit_sms_code", None)
            if submit_sms is None:
                raise ApiError(400, "UNSUPPORTED", "adapter does not support sms 2fa")
            result = adapter_api_call(submit_sms, body.device_id, body.code)
        else:
            result = adapter_api_call(adapter.submit_mfa, body.code)
        if adapter.auth_state() == "AUTHENTICATED":
            _resume_after_auth(adapter)
        return {"status": result}

    @app.get("/api/v1/auth/phones")
    def auth_phones(request: Request, account_id: int | None = None) -> dict:
        """可信手机号列表（SMS 2FA 目标）；空列表 = FIDO 分支信号（审计 §2）。"""
        require_admin(request)
        adapter, _runtime = account_adapter(account_id)
        list_phones = getattr(adapter, "list_trusted_phone_numbers", None)
        if list_phones is None:
            return {"phones": [], "supported": False}
        return {"phones": adapter_api_call(list_phones), "supported": True}

    @app.post("/api/v1/auth/sms")
    def auth_send_sms(request: Request, body: SmsBody) -> dict:
        require_admin(request)
        adapter, _runtime = account_adapter(body.account_id)
        send_sms = getattr(adapter, "send_sms_code", None)
        if send_sms is None:
            raise ApiError(400, "UNSUPPORTED", "adapter does not support sms 2fa")
        sent = bool(adapter_api_call(send_sms, body.device_id))
        if not sent:
            raise ApiError(502, "UPSTREAM_ERROR", "apple rejected sms code request")
        return {"status": "sent", "device_id": body.device_id}

    @app.get("/api/v1/auth/2sa/devices")
    def auth_2sa_devices(request: Request, account_id: int | None = None) -> dict:
        """旧版两步验证（2SA）可信设备列表。"""
        require_admin(request)
        adapter, _runtime = account_adapter(account_id)
        list_devices = getattr(adapter, "list_2sa_devices", None)
        if list_devices is None:
            return {"devices": [], "supported": False}
        return {"devices": adapter_api_call(list_devices), "supported": True}

    @app.post("/api/v1/auth/2sa/send")
    def auth_send_2sa(request: Request, body: TwoSaSendBody) -> dict:
        require_admin(request)
        adapter, _runtime = account_adapter(body.account_id)
        send_2sa = getattr(adapter, "send_2sa_code", None)
        if send_2sa is None:
            raise ApiError(400, "UNSUPPORTED", "adapter does not support 2sa")
        sent = bool(adapter_api_call(send_2sa, body.device))
        if not sent:
            raise ApiError(502, "UPSTREAM_ERROR", "apple rejected 2sa code request")
        return {"status": "sent"}

    @app.post("/api/v1/auth/2sa")
    def auth_submit_2sa(request: Request, body: TwoSaBody) -> dict:
        require_admin(request)
        adapter, _runtime = account_adapter(body.account_id)
        submit_2sa = getattr(adapter, "submit_2sa", None)
        if submit_2sa is None:
            raise ApiError(400, "UNSUPPORTED", "adapter does not support 2sa")
        result = adapter_api_call(submit_2sa, body.device, body.code)
        if adapter.auth_state() == "AUTHENTICATED":
            _resume_after_auth(adapter)
        return {"status": result}

    @app.get("/api/v1/auth/status")
    def auth_status(request: Request) -> dict:
        require_admin(request)
        state = container.adapter.auth_state()
        payload: dict = {
            "state": state,
            "adapter": container.adapter_kind,
            # 多账号：逐账号认证状态（含 display_name / next 引导）
            "accounts": [
                account_payload(container.account_runtimes[a])
                for a in container.account_order
            ],
        }
        # 主账号引导信号（兼容单账号 UI 流程）
        auth_next = getattr(container.adapter, "auth_next", None)
        if auth_next is not None:
            payload["next"] = auth_next()
        reason = getattr(container.adapter, "unavailable_reason", None)
        if reason:
            payload["adapter_reason"] = reason
        login_error = getattr(container.adapter, "login_error", None)
        if callable(login_error):
            err = login_error()
            if err:
                payload["login_error"] = err
        login_error_code = getattr(container.adapter, "login_error_code", None)
        if callable(login_error_code):
            code = login_error_code()
            if code:
                payload["login_error_code"] = code
        return payload
        # 真实适配器提供下一步引导信号（mfa_required / mfa_sms_available / 2sa_required）
        auth_next = getattr(container.adapter, "auth_next", None)
        if auth_next is not None:
            payload["next"] = auth_next()
        # 适配器不可用原因（依赖缺失等）—— 让 UI/调用方看到真实原因而非假状态
        reason = getattr(container.adapter, "unavailable_reason", None)
        if reason:
            payload["adapter_reason"] = reason
        # 真实登录失败的脱敏原因（fake 适配器无此接口）
        login_error = getattr(container.adapter, "login_error", None)
        if callable(login_error):
            err = login_error()
            if err:
                payload["login_error"] = err
        # 登录失败的稳定错误码（INVALID_CREDENTIALS / SRP_INIT_REFUSED 等），供前端 i18n
        login_error_code = getattr(container.adapter, "login_error_code", None)
        if callable(login_error_code):
            code = login_error_code()
            if code:
                payload["login_error_code"] = code
        return payload

    # ---------- 全局状态 ----------

    @app.get("/api/v1/status")
    def global_status(request: Request) -> dict:
        require_admin(request)
        completion, account_progress = completion_cache.get()
        # 活跃同步任务计数（非终态）：让 UI 诚实区分"运行中"与"空闲/待命"
        from sqlalchemy import func, select

        from backend.app.domain.state_machines import ACTIVE_TASK_STATES
        from backend.app.persistence.models import CloudResource, SyncTask

        with container.session_factory() as session:
            active_tasks = int(
                session.execute(
                    select(func.count())
                    .select_from(SyncTask)
                    .where(SyncTask.state.in_([s.value for s in ACTIVE_TASK_STATES]))
                ).scalar()
                or 0
            )
            # 队列画像：待下载 / 退避重试中（WebUI 同步卡片展示，让"在排队"可见）
            queue_counts = dict(
                session.execute(
                    select(SyncTask.state, func.count())
                    .where(SyncTask.state.in_(["PENDING", "RETRY_WAIT"]))
                    .group_by(SyncTask.state)
                ).all()
            )
            failed_tasks = int(
                session.execute(
                    select(func.count())
                    .select_from(SyncTask)
                    .where(SyncTask.state == "FAILED")
                ).scalar()
                or 0
            )
            # 最近失败（FAILED/RETRY_WAIT 各取最新几条）：文件名 + 失败原因，WebUI 通知面板数据源
            recent_failures = []
            failure_rows = session.execute(
                select(SyncTask, CloudResource.original_filename)
                .join(CloudResource, CloudResource.id == SyncTask.resource_id)
                .where(SyncTask.state.in_(["FAILED", "RETRY_WAIT"]))
                .order_by(SyncTask.updated_at.desc())
                .limit(6)
            ).all()
            for task, fname in failure_rows:
                recent_failures.append(
                    {
                        "task_id": task.id,
                        "file_name": fname or "unknown",
                        "state": task.state,
                        "error_code": task.last_error_code,
                        "error_message": (task.last_error_message or "")[:120],
                    }
                )
        return {
            "completion": completion,
            "adapter": container.adapter_kind,
            "sync_paused": container.sync_control.is_paused(),
            "scan_in_progress": container.scan_in_progress(),
            "active_tasks": active_tasks,
            "queue": {
                "pending": int(queue_counts.get("PENDING", 0)),
                "retry_wait": int(queue_counts.get("RETRY_WAIT", 0)),
            },
            "failed_tasks": failed_tasks,
            "recent_failures": recent_failures,
            # 实时下载画像（文件名 + 字节进度），WebUI 进度面板数据源
            "active_downloads": container.active_downloads(),
            "recent_downloads": container.recent_downloads(),
            # 批次节流画像（本批 X/Y · 批间休息），WebUI 展示
            "download_pacing": container.download_pacing(),
            "last_scan_run_id": container.last_scan_run_id,
            "confirmation_run_id": container.confirmation_run_id,
            # 多账号：逐账号完成判定（聚合结论见 completion）
            "accounts": account_progress,
            # 扫描实时进度（含最近终态摘要；供仪表盘/扫描页进度面板）
            "scan_progress": container.scan_progress_snapshot(),
        }

    # ---------- 扫描 ----------

    @app.post("/api/v1/scans", status_code=202)
    def create_scan(request: Request, body: dict | None = None) -> dict:
        require_admin(request)
        confirmation = bool(body.get("confirmation", False)) if body else False
        account_id = body.get("account_id") if body else None
        results = container.start_scan(confirmation=confirmation, account_id=account_id)
        if results is None:
            raise ApiError(409, "SCAN_IN_PROGRESS", "another scan is running")
        # 兼容形态：单账号（或指定账号）返回 scan_run_id；多账号另附 scan_runs 映射
        run_id = next(iter(results.values())) if results else None
        return {
            "scan_run_id": run_id,
            "scan_runs": {str(aid): rid for aid, rid in results.items()},
            "confirmation": confirmation,
        }

    @app.get("/api/v1/scans/logs")
    def scan_log_entries(
        request: Request,
        after_seq: int = Query(0, ge=0),
        limit: int = Query(200, ge=1, le=500),
    ) -> dict:
        """扫描实时日志（环形缓冲，增量拉取）。必须注册在 /scans/{scan_id} 之前。"""
        require_admin(request)
        return container.scan_logs(after_seq=after_seq, limit=limit)

    @app.get("/api/v1/scans/{scan_id}")
    def get_scan(request: Request, scan_id: int) -> dict:
        require_admin(request)
        from backend.app.persistence.models import ScanRun

        with container.session_factory() as session:
            run = session.get(ScanRun, scan_id)
            if run is None:
                raise ApiError(404, "NOT_FOUND", "scan not found")
            return {
                "id": run.id,
                "state": run.state,
                "coverage_state": run.coverage_state,
                "page_count": run.page_count,
                "observed_unique_count": run.observed_unique_count,
                "duplicate_count": run.duplicate_count,
                "terminal_observed": run.terminal_observed,
                "expected_asset_count": run.expected_asset_count,
                "manifest_digest": run.manifest_digest,
                "error_code": run.error_code,
                "error_detail": run.error_detail,
                "started_at": run.started_at.isoformat() if run.started_at else None,
                "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            }

    # ---------- 资源与任务 ----------

    @app.get("/api/v1/resources")
    def list_resources(
        request: Request,
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
        verify_state: str | None = None,
        account_id: int | None = None,
    ) -> dict:
        require_admin(request)
        from backend.app.persistence.models import CloudResource, Library, LocalFile

        with container.session_factory() as session:
            from sqlalchemy import func, select

            # 多账号过滤：经 library 归属账号（many-to-one 链，无行膨胀）
            base = (
                select(LocalFile)
                .join(CloudResource, CloudResource.id == LocalFile.resource_id)
                .join(Library, Library.id == CloudResource.library_id)
            )
            if verify_state:
                base = base.where(LocalFile.verify_level == verify_state)
            if account_id is not None:
                base = base.where(Library.account_id == account_id)
            total = session.scalar(
                select(func.count()).select_from(base.subquery())
            )
            rows = session.scalars(base.order_by(LocalFile.id).offset(offset).limit(limit)).all()
            return {
                "total": total,
                "items": [
                    {
                        "id": lf.id,
                        "resource_id": lf.resource_id,
                        "relative_path": lf.relative_path,
                        "size_bytes": lf.size_bytes,
                        "verify_level": lf.verify_level,
                        "state": lf.state,
                    }
                    for lf in rows
                ],
            }

    @app.get("/api/v1/tasks")
    def list_tasks(
        request: Request,
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
        state: str | None = None,
        account_id: int | None = None,
    ) -> dict:
        require_admin(request)
        from backend.app.persistence.models import CloudResource, Library, SyncTask

        with container.session_factory() as session:
            from sqlalchemy import func, select

            # 多账号过滤：经 resource → library 归属账号（many-to-one 链，无行膨胀）
            query = (
                select(SyncTask)
                .join(CloudResource, CloudResource.id == SyncTask.resource_id)
                .join(Library, Library.id == CloudResource.library_id)
            )
            if state:
                query = query.where(SyncTask.state == state)
            if account_id is not None:
                query = query.where(Library.account_id == account_id)
            total = session.scalar(select(func.count()).select_from(query.subquery()))
            rows = session.scalars(query.order_by(SyncTask.id).offset(offset).limit(limit)).all()
            return {
                "total": total,
                "items": [
                    {
                        "id": t.id,
                        "resource_id": t.resource_id,
                        "state": t.state,
                        "attempt_count": t.attempt_count,
                        "next_attempt_at": t.next_attempt_at.isoformat() if t.next_attempt_at else None,
                        "last_error_code": t.last_error_code,
                        "last_error_message": t.last_error_message,
                        "bytes_downloaded": t.bytes_downloaded,
                    }
                    for t in rows
                ],
            }

    @app.post("/api/v1/tasks/{task_id}/retry", status_code=202)
    def retry_task(request: Request, task_id: int) -> dict:
        require_admin(request)
        if not container.queue.manual_retry(task_id):
            raise ApiError(409, "NOT_RETRYABLE", "task not in retryable state")
        return {"status": "requeued", "task_id": task_id}

    @app.post("/api/v1/tasks/retry-failed", status_code=202)
    def retry_failed(request: Request) -> dict:
        require_admin(request)
        count = container.queue.retry_all_failed()
        return {"status": "requeued", "count": count}

    # ---------- 同步控制 ----------

    @app.post("/api/v1/sync/start", status_code=202)
    def sync_start(request: Request, body: dict) -> dict:
        """手动同步：以各库最近一次成功扫描为输入生成差异计划并入队。

        与扫描彻底解耦：扫描绝不自动触发下载。account_id 缺省 → 全部账号。
        全部库都没有可同步的成功扫描时返回 409（引导先扫描）。
        """
        require_admin(request)
        results = container.start_sync(account_id=(body or {}).get("account_id"))
        planned = {k: v for k, v in results.items() if v >= 0}
        skipped = {k: v for k, v in results.items() if v < 0}
        if not planned:
            raise ApiError(409, "NO_SUCCESSFUL_SCAN", "no successful scan to sync; run a scan first")
        return {"planned": planned, "skipped": skipped}

    @app.post("/api/v1/sync/pause")
    def sync_pause(request: Request) -> dict:
        require_admin(request)
        container.sync_control.set_paused(True)
        return {"paused": True}

    @app.post("/api/v1/sync/resume")
    def sync_resume(request: Request) -> dict:
        require_admin(request)
        container.sync_control.set_paused(False)
        return {"paused": False}

    # ---------- 校验 ----------

    @app.post("/api/v1/verifications", status_code=202)
    def create_verification(request: Request) -> dict:
        require_admin(request)
        result = container.trigger_scrub()
        return {"status": "scheduled", **result}

    # ---------- 迁移 ----------

    @app.post("/api/v1/migrations/preview", status_code=202)
    def migration_preview(request: Request, body: dict) -> dict:
        """只读 dry-run（spec §10）：LegacyDirectoryScanner 扫描旧目录并落库候选。"""
        require_admin(request)
        from dataclasses import asdict

        from sqlalchemy import select

        from backend.app.migration.scanner import LegacyDirectoryScanner
        from backend.app.persistence.models import MigrationCandidate

        path = str(body.get("path", "")).strip()
        if not path:
            raise ApiError(400, "VALIDATION", "path required")
        scanner = LegacyDirectoryScanner(container.session_factory, legacy_root=path)
        try:
            counts = scanner.preview()
        except ValueError as exc:
            raise ApiError(400, "VALIDATION", str(exc)) from exc

        migration_id = f"mig-{uuid.uuid4().hex[:12]}"
        with container.session_factory() as session:
            candidates = session.scalars(select(MigrationCandidate)).all()
            candidate_ids = [c.id for c in candidates]
            container.migration_previews[migration_id] = {
                "path": path,
                "candidate_ids": candidate_ids,
            }
        return {
            "status": "preview_complete",
            "migration_id": migration_id,
            "path": path,
            "counts": asdict(counts),
            "candidates": [
                {
                    "id": c.id,
                    "resource_id": c.resource_id,
                    "relative_path": c.relative_path,
                    "match_level": c.match_level,
                    "state": c.state,
                    "reason": c.reason,
                }
                for c in candidates
            ],
        }

    @app.post("/api/v1/migrations/{migration_id}/apply", status_code=202)
    def migration_apply(request: Request, migration_id: str, body: dict | None = None) -> dict:
        """用户确认后纳管 CONTENT_VERIFIED 候选（只读纳管，不移动/不删除旧文件）。"""
        require_admin(request)
        from backend.app.migration.scanner import LegacyDirectoryScanner

        preview = container.migration_previews.get(migration_id)
        if preview is None:
            raise ApiError(404, "NOT_FOUND", "migration preview not found")
        body = body or {}
        candidate_ids = body.get("candidate_ids") or preview["candidate_ids"]
        storage_root_id = int(body.get("storage_root_id", container.storage_root_id))
        try:
            ids = [int(cid) for cid in candidate_ids]
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "VALIDATION", f"bad candidate_ids: {exc}") from exc
        scanner = LegacyDirectoryScanner(container.session_factory, legacy_root=preview["path"])
        try:
            applied = scanner.apply_confirmed(ids, storage_root_id)
        except ValueError as exc:
            raise ApiError(400, "VALIDATION", str(exc)) from exc
        return {"status": "applied", "migration_id": migration_id, "applied": applied}

    # ---------- 设置 ----------

    _SETTINGS_WHITELIST = {
        "download_workers": (1, 3),
        "daily_scan_enabled": None,
        "confirmation_scan_interval_minutes": (1, 1440),
        "scrub_interval_days": (1, 365),
        "min_verify_level": None,
    }

    @app.get("/api/v1/settings")
    def get_settings(request: Request) -> dict:
        require_admin(request)
        from backend.app.persistence.models import Setting

        with container.session_factory() as session:
            from sqlalchemy import select

            rows = session.scalars(select(Setting)).all()
            # value 落库为 JSON 编码；返回给前端前解析回真实类型（数字/布尔）
            parsed: dict = {}
            for r in rows:
                try:
                    parsed[r.key] = json.loads(r.value)
                except (TypeError, ValueError):
                    parsed[r.key] = r.value
            return parsed

    @app.patch("/api/v1/settings")
    def patch_settings(request: Request, body: dict) -> dict:
        require_admin(request)
        from backend.app.persistence.models import Setting

        for key, value in body.items():
            spec = _SETTINGS_WHITELIST.get(key)
            if spec is None and key not in _SETTINGS_WHITELIST:
                raise ApiError(400, "VALIDATION", f"unknown setting: {key}")
            if spec is not None:
                low, high = spec
                if not isinstance(value, (int, float)) or not (low <= value <= high):
                    raise ApiError(400, "VALIDATION", f"{key} out of range [{low},{high}]")
        with container.session_factory() as session, session.begin():
            for key, value in body.items():
                existing = session.get(Setting, key)
                payload = json.dumps(value)
                if existing is None:
                    session.add(Setting(key=key, value=payload))
                else:
                    existing.value = payload
        # download_workers 变更即时生效：重建 worker 线程池
        if "download_workers" in body:
            try:
                new_count = int(body["download_workers"])
                container.restart_workers(worker_count=new_count)
            except (TypeError, ValueError):
                pass
        return {"status": "updated"}

    # ---------- Tailscale 管理（change: web-tailscale-login） ----------

    def ts_error(exc: TailscaleError) -> ApiError:
        return ApiError(exc.status, exc.code, exc.message)

    @app.get("/api/v1/tailscale/status")
    def tailscale_status(request: Request) -> dict:
        require_admin(request)
        try:
            return ts.status()
        except TailscaleError as exc:
            raise ts_error(exc) from exc

    @app.post("/api/v1/tailscale/login", status_code=202)
    def tailscale_login(request: Request) -> dict:
        require_admin(request)
        try:
            return ts.start_login()
        except TailscaleError as exc:
            raise ts_error(exc) from exc

    @app.get("/api/v1/tailscale/login/poll")
    def tailscale_login_poll(request: Request) -> dict:
        require_admin(request)
        try:
            return ts.poll_login()
        except TailscaleError as exc:
            raise ts_error(exc) from exc

    @app.post("/api/v1/tailscale/logout")
    def tailscale_logout(request: Request) -> dict:
        require_admin(request)
        try:
            return ts.logout()
        except TailscaleError as exc:
            raise ts_error(exc) from exc

    @app.post("/api/v1/tailscale/serve")
    def tailscale_serve(request: Request, body: ServeBody) -> dict:
        require_admin(request)
        try:
            return ts.set_serve(body.enabled)
        except TailscaleError as exc:
            raise ts_error(exc) from exc

    # ---------- Telegram 渠道管理（change: telegram-webui-channel） ----------
    # 契约：token 永不回传（尾 4 位掩码）；配置三层优先级 env > store > 旧文件；
    # 全部端点挂 require_admin，错误走统一 ApiError 信封且消息不含 token。

    def tg_error(exc: TelegramControlError) -> ApiError:
        return ApiError(exc.status, exc.code, exc.message)

    @app.get("/api/v1/telegram/status")
    def telegram_status(request: Request) -> dict:
        require_admin(request)
        return telegram_control.status()

    @app.put("/api/v1/telegram/config")
    def telegram_save_config(request: Request, body: TelegramConfigBody) -> dict:
        """保存配置 → 加密写入 secrets store → 热重启 channel。

        token 可选（design D2 修订版）：已配置且空/缺省 = 保持现有 token 仅更新
        chat_ids；`****` 开头 = 掩码值非法形态（422，与是否已配置无关）；
        未配置且空 = 422（必须提供初始 token）。
        """
        require_admin(request)
        token = (body.token or "").strip()
        # 掩码值形态校验（spec：保存掩码值不产生合法 token）
        if token.startswith("****"):
            raise ApiError(422, "VALIDATION", "masked token is not a valid bot token; paste the full token from BotFather")
        if not token:
            existing, _chats, _source = telegram_control.resolve_config()
            if not existing:
                raise ApiError(422, "VALIDATION", "token required")
            token = existing
        try:
            telegram_control.save_config(token, body.chat_ids)
        except TelegramControlError as exc:
            raise tg_error(exc) from exc
        return {
            "status": "saved",
            "config_source": "store",
            "chat_ids": body.chat_ids,
            "token_masked": mask_token(token),
        }

    @app.post("/api/v1/telegram/config/migrate")
    def telegram_migrate(request: Request) -> dict:
        """旧明文文件迁移：写 store、删文件（删除失败仅警告）；无可迁移内容 → 409。"""
        require_admin(request)
        try:
            return telegram_control.migrate_legacy()
        except TelegramControlError as exc:
            raise tg_error(exc) from exc

    @app.post("/api/v1/telegram/test")
    def telegram_test(request: Request, body: TelegramTestBody) -> dict:
        """测试消息：指定（须在 allowed 列表）或全部 allowed chat；无目标 → 明确失败。"""
        require_admin(request)
        try:
            return telegram_control.test_message(body.chat_id)
        except TelegramControlError as exc:
            raise tg_error(exc) from exc

    @app.get("/api/v1/telegram/pending_chats")
    def telegram_pending_chats(request: Request) -> list[dict]:
        require_admin(request)
        return telegram_control.pending_chats()

    @app.post("/api/v1/telegram/pending_chats/{chat_id}")
    def telegram_resolve_pending(request: Request, chat_id: int, body: TelegramPendingActionBody) -> dict:
        require_admin(request)
        try:
            return telegram_control.resolve_pending(chat_id, body.action.strip().lower())
        except TelegramControlError as exc:
            raise tg_error(exc) from exc

    # ---------- SSE ----------

    @app.get("/api/v1/events")
    async def sse_events(request: Request, after_seq: int = Query(0, ge=0)):
        """实时事件流：状态快照 + 扫描日志回放（环形缓冲）+ EventHub 实时事件。

        数据源为线程安全的 EventHub（TaskQueue/扫描器/Telegram 共享）；
        订阅先于回放，重复事件由客户端按 seq 去重，断线重连时浏览器
        重放原 after_seq，由环形缓冲回放补齐缺口。
        """
        require_admin(request)
        hub_queue = container.hub.subscribe()

        async def stream():
            try:
                yield {"event": "snapshot", "data": json.dumps(global_status_snapshot())}
                # 回放 after_seq 之后的既有日志（订阅已建立，不会漏；重复由 seq 去重）
                for entry in container.scan_logs(after_seq=after_seq, limit=500)["entries"]:
                    yield {"event": "scan_progress", "data": json.dumps(entry)}
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        # EventHub 在工作线程发布：阻塞 get 放到线程池，避免占用事件循环
                        event = await asyncio.to_thread(hub_queue.get, True, 15.0)
                        yield {"event": event.get("type", "update"), "data": json.dumps(event)}
                    except queue.Empty:
                        yield {"event": "ping", "data": "{}"}
            finally:
                container.hub.unsubscribe(hub_queue)

        return EventSourceResponse(stream())

    def global_status_snapshot() -> dict:
        # 与 /api/v1/status 同一份缓存快照：SSE 每次建连（含每次刷新页面）不再重算
        completion, _accounts = completion_cache.get()
        return {
            "completion": completion,
            "adapter": container.adapter_kind,
        }

    return app
