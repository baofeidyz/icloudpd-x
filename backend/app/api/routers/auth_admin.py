"""管理员会话认证：login/logout/csrf/setup/change-password。"""

from __future__ import annotations

from fastapi import APIRouter, Request, Response

from backend.app.api.common import (
    ApiContext,
    ApiError,
    ChangePasswordBody,
    LoginBody,
)
from backend.app.api.security import (
    apply_csrf_cookie,
    apply_session_cookie,
    clear_session_cookie,
    request_is_https,
)


def register(app, ctx: ApiContext):
    """注册本域路由（order-preserving；body 与拆分前逐字一致）。"""
    sessions = ctx.sessions
    mfa = ctx.mfa
    require_admin = ctx.require_admin

    router = APIRouter()

    @router.post("/api/v1/auth/login")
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
            secret = sessions.get_secret(mfa.KEY_TOTP)
            if not body.code:
                raise ApiError(401, "TOTP_REQUIRED", "totp code required")
            if not mfa.verify_code(secret, body.code):
                sessions.rate_limiter.record_failure(client_key)
                raise ApiError(401, "TOTP_INVALID", "invalid totp code")
        token, csrf = result
        secure = request_is_https(request)
        apply_session_cookie(response, token, secure=secure)
        apply_csrf_cookie(response, csrf, secure=secure)
        return {"status": "authenticated", "csrf_token": csrf}

    @router.post("/api/v1/auth/logout")
    def auth_logout(response: Response) -> dict:
        sessions.logout()
        clear_session_cookie(response)
        return {"status": "logged_out"}

    @router.get("/api/v1/auth/csrf")
    def auth_csrf(request: Request, response: Response) -> dict:
        """页面刷新后凭会话 cookie 重新取 CSRF token（api.ts 启动时引导）。"""
        require_admin(request)
        response.headers["Cache-Control"] = "no-store"
        return {"csrf_token": sessions.current_csrf_token()}

    @router.get("/api/v1/auth/setup-required")
    def auth_setup_required() -> dict:
        # tailscale_supported：非 Docker 部署时前端隐藏「远程访问」导航与路由
        from backend.app.tailscale.service import in_container

        return {
            "setup_required": not sessions.has_password(),
            "tailscale_supported": in_container(),
            # 登录页据此渲染：注册过通行密钥后密码登录整体禁用
            "password_login_disabled": mfa.password_login_disabled(),
        }

    @router.post("/api/v1/auth/setup")
    def auth_setup(body: LoginBody, request: Request, response: Response) -> dict:
        if sessions.has_password():
            raise ApiError(409, "ALREADY_CONFIGURED", "admin password already set")
        sessions.set_password(body.password)
        result = sessions.login(body.password, "setup")
        token, csrf = result
        secure = request_is_https(request)
        apply_session_cookie(response, token, secure=secure)
        apply_csrf_cookie(response, csrf, secure=secure)
        return {"status": "configured", "csrf_token": csrf}

    @router.post("/api/v1/auth/change-password")
    def auth_change_password(body: ChangePasswordBody, request: Request) -> dict:
        """管理员修改密码：验旧密码 → 设新密码 → 作废全部会话（需重新登录）。"""
        require_admin(request)
        if not sessions.change_password(body.old_password, body.new_password):
            raise ApiError(401, "BAD_CREDENTIALS", "old password incorrect")
        return {"status": "changed"}
    app.include_router(router)
