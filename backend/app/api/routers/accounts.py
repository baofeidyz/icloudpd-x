"""多账号清单与注册（认证状态脱敏，无 Apple ID 明文）。"""

from __future__ import annotations

from functools import partial

from fastapi import APIRouter, Request

from backend.app.api.common import (
    AccountIcloudBody,
    AddAccountBody,
    ApiContext,
    ApiError,
    _mask_username,
    adapter_api_call,
)


def register(app, ctx: ApiContext):
    """注册本域路由（order-preserving；body 与拆分前逐字一致）。"""
    container = ctx.container
    require_admin = ctx.require_admin

    router = APIRouter()

    @router.get("/api/v1/accounts")
    def list_accounts(request: Request) -> dict:
        """多账号清单：每账号认证状态与下一步引导（脱敏，无 Apple ID 明文）。

        bootstrap 出的未绑定占位账号（display_name=None，key="local"）不对外呈现：
        用户从未输入过 Apple ID，UI 上等同于「一个账号都没有」。
        """
        require_admin(request)
        runtimes = [container.account_runtimes[a] for a in container.account_order]
        return {
            "accounts": [
                ctx.account_payload(rt) for rt in runtimes if rt.display_name is not None
            ],
            "adapter": container.adapter_kind,
        }

    @router.post("/api/v1/accounts", status_code=201)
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
        adapter, _rt = ctx.adapter_for(account_id)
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

    @router.post("/api/v1/accounts/{account_id}/icloud")
    def account_icloud_start(request: Request, account_id: int, body: AccountIcloudBody) -> dict:
        """对既有账号发起（重新）登录：密码写入该账号受限文件后走 begin_login。"""
        require_admin(request)
        runtime = container.runtime_for(account_id)
        if runtime is None:
            raise ApiError(404, "NOT_FOUND", "account not found")
        adapter, _rt = ctx.adapter_for(account_id)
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
    app.include_router(router)
