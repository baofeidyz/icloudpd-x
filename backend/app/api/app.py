"""REST API 应用（spec §12）：应用装配 + 统一错误信封 + 生命周期。

路由按域注册（api-router-split）：routers/ 包每域一个 register(app, ctx)；
完成度聚合下沉 service/completion_aggregate.py（此处 re-export 兼容旧导入路径）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse

from backend.app import lifecycle
from backend.app.api.admin_mfa import AdminMfa
from backend.app.api.common import ApiContext
from backend.app.api.routers import (
    accounts as accounts_router,
)
from backend.app.api.routers import (
    auth_admin,
    cleanup,
    health,
    icloud_auth,
    mfa_admin,
)
from backend.app.api.routers import (
    fs as fs_router,
)
from backend.app.api.routers import (
    migration as migration_router,
)
from backend.app.api.routers import (
    scope as scope_router,
)
from backend.app.api.routers import (
    settings as settings_router,
)
from backend.app.api.routers import (
    sse as sse_router,
)
from backend.app.api.routers import (
    sync as sync_router,
)
from backend.app.api.routers import (
    tailscale as tailscale_router,
)
from backend.app.api.routers import (
    telegram as telegram_router,
)
from backend.app.api.routers import (
    webhooks as webhooks_router,
)
from backend.app.api.security import (
    SESSION_COOKIE,
    AdminSessionManager,
    ApiError,
    error_response,
)
from backend.app.channel.control import TelegramControl
from backend.app.channel.webhook.control import WebhookControl
from backend.app.service import ServiceContainer
from backend.app.service.completion_aggregate import (  # noqa: F401 —— 兼容 re-export
    CompletionSnapshotCache,
    _account_completion_payload_from,
    _account_run_evaluations,
    _aggregate_from_run_evaluations,
    _merge_evaluations,
)
from backend.app.tailscale import TailscaleConfig, TailscaleService

logger = logging.getLogger(__name__)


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
    scheduler=None,  # noqa: ANN001 —— BackupScheduler；传入后 PATCH settings 即时生效
    *,
    managed: bool = False,
) -> FastAPI:
    sessions = AdminSessionManager(config_dir=config_dir or os.environ.get("CONFIG_DIR"))
    # 管理员 MFA：TOTP + 通行密钥（复用 sessions 的加密 SecretStore；无 store 时仅内存）
    mfa = AdminMfa(sessions.secret_store)
    # Telegram 控制面：外部传入（main.py，扇出线程同源）或内部新建（测试/API-only）。
    # store 必须与 sessions 共享同一 SecretStore 实例——多个实例各自持有内存快照，
    # 交叉写入会相互覆盖整份 secrets.json（secret_store 属性返回原实例，同一性保持）。
    if telegram_control is None:
        telegram_control = TelegramControl(
            container,
            config_dir=config_dir or os.environ.get("CONFIG_DIR"),
            store=sessions.secret_store,
        )
    else:
        telegram_control.set_store(sessions.secret_store)
        if not managed:
            telegram_control.ensure_started()
    # Webhook 控制面：配置存 sessions 的 SecretStore（与 Telegram token 同一加密存储、
    # 同一实例——多实例会相互覆盖整份 secrets.json）。渠道挂到 TelegramControl 的
    # ChannelManager 上共享同一扇出线程：渠道自身有独立投递线程，不会拖慢他人。
    webhook_control = WebhookControl(container.hub, sessions.secret_store, manager=telegram_control.manager)
    if not managed:
        webhook_control.start()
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

        while not lifecycle.stopping.is_set() and time.monotonic() < deadline and not container.adapter_ready():
            await asyncio.sleep(0.5)
        if lifecycle.stopping.is_set():
            yield
            return
        recovery = container.recover(startup=True)
        logger.info("startup recovery: %s", recovery)
        if not lifecycle.stopping.is_set():
            if managed:
                telegram_control.start()
                scheduler.start()
                container.sync_watcher.start()
                container.start_background_verification()
                if not lifecycle.stopping.is_set():
                    lifecycle.state = "RUNNING"
                    logger.info("[Lifecycle] state=RUNNING")
            container.start_workers(worker_count=_read_worker_count(container))
            if managed:
                container.resume_interrupted_scans()
        yield
        if not managed:
            container.stop_workers()

    app = FastAPI(title="icloudpd-x", version="0.0.8-beta.1", lifespan=lifespan)
    app.state.admin_mfa = mfa  # 测试与诊断可直达 MFA 状态
    app.state.telegram = telegram_control  # 测试可注入 fake transport 驱动全链路
    app.state.webhook = webhook_control

    # ---------- 中间件：请求 ID + 统一错误 ----------

    @app.middleware("http")
    async def error_middleware(request: Request, call_next):
        request_id = uuid.uuid4().hex[:12]
        if lifecycle.stopping.is_set():
            return error_response(503, "STOPPING", "Service stopping", request_id)
        request.state.request_id = request_id  # 异常 handler 同信封复用
        try:
            response = await call_next(request)
        except ApiError as exc:
            return error_response(exc.status_code, exc.code, exc.message, request_id)
        except Exception:  # noqa: BLE001
            logger.exception("unhandled error on %s", request.url.path)
            return error_response(500, "INTERNAL", "internal error", request_id)
        response.headers["X-Request-Id"] = request_id
        return response

    # ---------- 统一错误信封：422 校验错误 / 404 未知路径（security-contract-fixes D6）----------

    def _envelope(request: Request, status_code: int, code: str, message: str) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None) or uuid.uuid4().hex[:12]
        return error_response(status_code, code, message, request_id)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError):
        summary = "; ".join(
            f"{'.'.join(str(loc) for loc in err['loc'])}: {err['msg']}" for err in exc.errors()[:3]
        )
        return _envelope(request, 422, "VALIDATION", summary or "request validation failed")

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(request: Request, exc: StarletteHTTPException):
        code = "NOT_FOUND" if exc.status_code == 404 else "HTTP_ERROR"
        detail = str(exc.detail) if exc.detail else exc.__class__.__name__
        return _envelope(request, exc.status_code, code, detail)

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

    # ---------- 路由按域注册（保持原定义顺序；body 见 routers/ 各域模块） ----------

    ctx = ApiContext(
        container=container,
        telegram_control=telegram_control,
        ts=ts,
        completion_cache=completion_cache,
        sessions=sessions,
        mfa=mfa,
        scheduler=scheduler,
        require_admin=require_admin,
        webhook_control=webhook_control,
    )
    health.register(app, ctx)
    auth_admin.register(app, ctx)
    mfa_admin.register(app, ctx)
    accounts_router.register(app, ctx)
    scope_router.register(app, ctx)
    fs_router.register(app, ctx)
    icloud_auth.register(app, ctx)
    sync_router.register(app, ctx)
    cleanup.register(app, ctx)
    migration_router.register(app, ctx)
    settings_router.register(app, ctx)
    tailscale_router.register(app, ctx)
    telegram_router.register(app, ctx)
    webhooks_router.register(app, ctx)
    sse_router.register(app, ctx)
    return app
