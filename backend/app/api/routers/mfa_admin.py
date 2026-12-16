"""管理员 MFA：TOTP 2FA + 通行密钥（admin_mfa.py）。"""

from __future__ import annotations

from fastapi import APIRouter, Request, Response

from backend.app.api.admin_mfa import (
    creation_options_json,
    otpauth_uri,
    request_options_json,
    webauthn_context_from_request,
)
from backend.app.api.common import (
    ApiContext,
    ApiError,
    MfaBody,
    PasskeyDeleteBody,
    PasskeyLoginBody,
    PasskeyRegisterBody,
    PasskeyRenameBody,
)
from backend.app.api.security import (
    apply_csrf_cookie,
    apply_session_cookie,
    request_is_https,
)


def register(app, ctx: ApiContext):
    """注册本域路由（order-preserving；body 与拆分前逐字一致）。"""
    sessions = ctx.sessions
    mfa = ctx.mfa
    require_admin = ctx.require_admin

    router = APIRouter()


    @router.get("/api/v1/auth/mfa")
    def auth_mfa_status(request: Request) -> dict:
        require_admin(request)
        return {
            "totp_enabled": mfa.totp_enabled(),
            "passkeys": mfa.passkeys(),
            "password_login_disabled": mfa.password_login_disabled(),
        }

    @router.post("/api/v1/auth/totp/setup")
    def auth_totp_setup(request: Request) -> dict:
        """生成待确认 secret（未启用）；前端展示 otpauth URI/二维码 + 手动录入密文。"""
        require_admin(request)
        secret = mfa.totp_setup()
        return {"secret": secret, "otpauth_uri": otpauth_uri(secret)}

    @router.post("/api/v1/auth/totp/confirm")
    def auth_totp_confirm(body: MfaBody, request: Request) -> dict:
        require_admin(request)
        if not mfa.totp_confirm(body.code):
            raise ApiError(401, "TOTP_INVALID", "invalid totp code")
        return {"status": "totp_enabled"}

    @router.post("/api/v1/auth/totp/disable")
    def auth_totp_disable(body: MfaBody, request: Request) -> dict:
        require_admin(request)
        if not mfa.totp_disable(body.code):
            raise ApiError(401, "TOTP_INVALID", "invalid totp code")
        return {"status": "totp_disabled"}

    @router.post("/api/v1/auth/passkeys/register/options")
    def auth_passkey_register_options(request: Request) -> dict:
        require_admin(request)
        rp_id, origin = webauthn_context_from_request(request)
        options, state_key = mfa.passkey_register_begin(rp_id, origin)
        return {"options": creation_options_json(options), "state_key": state_key}

    @router.post("/api/v1/auth/passkeys/register")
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

    @router.post("/api/v1/auth/passkeys/delete")
    def auth_passkey_delete(body: PasskeyDeleteBody, request: Request) -> dict:
        require_admin(request)
        if not mfa.passkey_delete(body.id):
            raise ApiError(404, "PASSKEY_NOT_FOUND", "unknown credential id")
        return {
            "status": "deleted",
            "password_login_disabled": mfa.password_login_disabled(),
        }

    @router.post("/api/v1/auth/passkeys/rename")
    def auth_passkey_rename(body: PasskeyRenameBody, request: Request) -> dict:
        """重命名通行密钥备注（纯展示标签）。"""
        require_admin(request)
        if not mfa.passkey_rename(body.id, body.label):
            raise ApiError(404, "PASSKEY_NOT_FOUND", "unknown credential id")
        return {"status": "renamed"}

    @router.get("/api/v1/auth/passkey/login-options")
    def auth_passkey_login_options(request: Request, response: Response) -> dict:
        """公开端点：登录页发起通行密钥断言。未注册任何 passkey 时返回 404。"""
        rp_id, origin = webauthn_context_from_request(request)
        try:
            options, state_key = mfa.passkey_auth_begin(rp_id, origin)
        except ValueError:
            raise ApiError(404, "NO_PASSKEY", "no passkey registered") from None
        response.headers["Cache-Control"] = "no-store"
        return {"options": request_options_json(options), "state_key": state_key}

    @router.post("/api/v1/auth/passkey/login")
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
        secure = request_is_https(request)
        apply_session_cookie(response, token, secure=secure)
        apply_csrf_cookie(response, csrf, secure=secure)
        return {"status": "authenticated", "csrf_token": csrf}
    app.include_router(router)
