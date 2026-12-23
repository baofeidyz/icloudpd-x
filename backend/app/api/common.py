"""API 层共享：请求模型、适配器异常转换、跨域助手与路由装配上下文。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Request
from pydantic import BaseModel, Field

from backend.app.adapters.base import AdapterError, AuthRequiredError
from backend.app.api.security import ApiError
from backend.app.channel.control import TelegramControl
from backend.app.service import ServiceContainer
from backend.app.service.completion_aggregate import CompletionSnapshotCache
from backend.app.tailscale import TailscaleService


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


@dataclass
class ApiContext:
    """create_app 装配产物：Router 各域共享的依赖与跨域助手。"""

    container: ServiceContainer
    telegram_control: TelegramControl
    ts: TailscaleService
    completion_cache: CompletionSnapshotCache
    sessions: object  # AdminSessionManager（避免与 security 循环 import，运行期传实参）
    mfa: object  # AdminMfa
    scheduler: object | None = None
    # Webhook 控制面（object 以避免循环 import；create_app 一定传入 WebhookControl）
    webhook_control: object | None = None
    require_admin: Callable[[Request], None] = None  # type: ignore[assignment]

    def adapter_for(self, account_id: int | None):
        """多账号路由：按 account_id 取账号适配器；None/未知 → 容器默认（主账号）。"""
        runtime = self.container.runtime_for(account_id)
        if runtime is None or runtime.adapter is None:
            return self.container.adapter, None
        return runtime.adapter, runtime

    def account_payload(self, runtime) -> dict:
        adapter = runtime.adapter or self.container.adapter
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

    def scope_runtime(self, account_id: int | None):
        runtime = self.container.runtime_for(account_id)
        if runtime is None:
            raise ApiError(404, "NOT_FOUND", "account not found")
        return runtime
