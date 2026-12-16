"""iCloud 账号认证：登录/MFA 提交/短信/2SA/状态（按账号路由适配器）。"""

from __future__ import annotations

import logging
from functools import partial

from fastapi import APIRouter, Request

from backend.app.api.common import (
    ApiContext,
    ApiError,
    MfaBody,
    SmsBody,
    TwoSaBody,
    TwoSaSendBody,
    _mask_username,
    adapter_api_call,
)

logger = logging.getLogger(__name__)


def _resume_after_auth(ctx: ApiContext, adapter: object) -> None:
    """认证成功后解冻队列：AUTH_REQUIRED 任务放回 PENDING（僵尸标记清除）。"""
    try:
        resumed = ctx.container.queue.reset_auth_required()
        if resumed:
            logger.info("auth restored; resumed %d AUTH_REQUIRED tasks", resumed)
    except Exception:  # noqa: BLE001 —— 解冻失败不应回滚认证本身
        logger.exception("resuming AUTH_REQUIRED tasks after auth failed")


def register(app, ctx: ApiContext):
    """注册本域路由（order-preserving；body 与拆分前逐字一致）。"""
    container = ctx.container
    require_admin = ctx.require_admin

    router = APIRouter()

    @router.post("/api/v1/auth/icloud")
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
        adapter, runtime = ctx.adapter_for(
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

    @router.post("/api/v1/auth/mfa")
    def auth_mfa(request: Request, body: MfaBody) -> dict:
        require_admin(request)
        adapter, _runtime = ctx.adapter_for(body.account_id)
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
            _resume_after_auth(ctx, adapter)
        return {"status": result}

    @router.get("/api/v1/auth/phones")
    def auth_phones(request: Request, account_id: int | None = None) -> dict:
        """可信手机号列表（SMS 2FA 目标）；空列表 = FIDO 分支信号（审计 §2）。"""
        require_admin(request)
        adapter, _runtime = ctx.adapter_for(account_id)
        list_phones = getattr(adapter, "list_trusted_phone_numbers", None)
        if list_phones is None:
            return {"phones": [], "supported": False}
        return {"phones": adapter_api_call(list_phones), "supported": True}

    @router.post("/api/v1/auth/sms")
    def auth_send_sms(request: Request, body: SmsBody) -> dict:
        require_admin(request)
        adapter, _runtime = ctx.adapter_for(body.account_id)
        send_sms = getattr(adapter, "send_sms_code", None)
        if send_sms is None:
            raise ApiError(400, "UNSUPPORTED", "adapter does not support sms 2fa")
        sent = bool(adapter_api_call(send_sms, body.device_id))
        if not sent:
            raise ApiError(502, "UPSTREAM_ERROR", "apple rejected sms code request")
        return {"status": "sent", "device_id": body.device_id}

    @router.get("/api/v1/auth/2sa/devices")
    def auth_2sa_devices(request: Request, account_id: int | None = None) -> dict:
        """旧版两步验证（2SA）可信设备列表。"""
        require_admin(request)
        adapter, _runtime = ctx.adapter_for(account_id)
        list_devices = getattr(adapter, "list_2sa_devices", None)
        if list_devices is None:
            return {"devices": [], "supported": False}
        return {"devices": adapter_api_call(list_devices), "supported": True}

    @router.post("/api/v1/auth/2sa/send")
    def auth_send_2sa(request: Request, body: TwoSaSendBody) -> dict:
        require_admin(request)
        adapter, _runtime = ctx.adapter_for(body.account_id)
        send_2sa = getattr(adapter, "send_2sa_code", None)
        if send_2sa is None:
            raise ApiError(400, "UNSUPPORTED", "adapter does not support 2sa")
        sent = bool(adapter_api_call(send_2sa, body.device))
        if not sent:
            raise ApiError(502, "UPSTREAM_ERROR", "apple rejected 2sa code request")
        return {"status": "sent"}

    @router.post("/api/v1/auth/2sa")
    def auth_submit_2sa(request: Request, body: TwoSaBody) -> dict:
        require_admin(request)
        adapter, _runtime = ctx.adapter_for(body.account_id)
        submit_2sa = getattr(adapter, "submit_2sa", None)
        if submit_2sa is None:
            raise ApiError(400, "UNSUPPORTED", "adapter does not support 2sa")
        result = adapter_api_call(submit_2sa, body.device, body.code)
        if adapter.auth_state() == "AUTHENTICATED":
            _resume_after_auth(ctx, adapter)
        return {"status": result}

    @router.get("/api/v1/auth/status")
    def auth_status(request: Request) -> dict:
        require_admin(request)
        state = container.adapter.auth_state()
        payload: dict = {
            "state": state,
            "adapter": container.adapter_kind,
            # 多账号：逐账号认证状态（含 display_name / next 引导）
            "accounts": [
                ctx.account_payload(container.account_runtimes[a])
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
    app.include_router(router)
