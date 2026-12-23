"""Webhook 管理 API（通知阶段 → HTTP 端点；含 MT Photos 图库扫描预设）。

契约：
- 全部端点挂 require_admin；写请求受 CSRF 防护（require_admin 内统一处理）
- 密钥绝不回传：响应中的密钥字段一律掩码（**** + 尾 4 位）
- 提交掩码值（****xxxx）或留空 = 保持已保存的密钥（与 Telegram token 一致）
- 配置写入加密 SecretStore；保存/删除/启停【热生效】，无需重启
- 「发送测试请求」会用样例事件【真实发送】到目标端点。对 MT Photos 预设
  而言这会真的触发一次图库扫描——属于有副作用的调试操作。
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from backend.app.api.common import ApiContext, ApiError
from backend.app.channel.webhook.control import WebhookControl, sample_context
from backend.app.channel.webhook.models import STAGES, WebhookConfigError
from backend.app.channel.webhook.templating import TemplateValueError


def _err(exc: WebhookConfigError) -> ApiError:
    return ApiError(exc.status, exc.code, exc.message)


def register(app, ctx: ApiContext):
    webhook_control: WebhookControl = ctx.webhook_control
    require_admin = ctx.require_admin
    router = APIRouter()

    @router.get("/api/v1/webhooks")
    def list_webhooks(request: Request) -> dict:
        require_admin(request)
        return {"endpoints": webhook_control.masked_endpoints(), "status": webhook_control.status()}

    @router.get("/api/v1/webhooks/meta")
    def webhook_meta(request: Request) -> dict:
        """阶段与可用变量（WebUI 表单的变量提示数据源）。"""
        require_admin(request)
        return {
            "stages": [{"id": sid, **spec} for sid, spec in STAGES.items()],
            "sample_event": {k: v for k, v in sample_context().items() if k != "event"},
        }

    @router.post("/api/v1/webhooks")
    def create_webhook(request: Request, body: dict) -> dict:
        require_admin(request)
        if body.get("id"):
            raise ApiError(422, "VALIDATION", "use PUT /api/v1/webhooks/{id} to update an endpoint")
        try:
            return webhook_control.save({**body, "id": None})
        except (WebhookConfigError, TemplateValueError) as exc:
            raise _translate(exc) from exc

    @router.put("/api/v1/webhooks/{endpoint_id}")
    def update_webhook(request: Request, endpoint_id: str, body: dict) -> dict:
        require_admin(request)
        try:
            return webhook_control.save({**body, "id": endpoint_id})
        except (WebhookConfigError, TemplateValueError) as exc:
            raise _translate(exc) from exc

    @router.delete("/api/v1/webhooks/{endpoint_id}")
    def delete_webhook(request: Request, endpoint_id: str) -> dict:
        require_admin(request)
        try:
            webhook_control.delete(endpoint_id)
        except WebhookConfigError as exc:
            raise _err(exc) from exc
        return {"status": "deleted", "id": endpoint_id}

    @router.patch("/api/v1/webhooks/{endpoint_id}")
    def patch_webhook(request: Request, endpoint_id: str, body: dict) -> dict:
        """局部修改：目前仅 enabled（启停开关）。"""
        require_admin(request)
        if set(body) != {"enabled"} or not isinstance(body["enabled"], bool):
            raise ApiError(422, "VALIDATION", 'body must be exactly {"enabled": true|false}')
        try:
            return webhook_control.set_enabled(endpoint_id, body["enabled"])
        except WebhookConfigError as exc:
            raise _err(exc) from exc

    # ---------- 调试（仅手动发送：不记历史、不重放） ----------

    @router.post("/api/v1/webhooks/{endpoint_id}/test")
    def test_webhook(request: Request, endpoint_id: str) -> dict:
        require_admin(request)
        try:
            return webhook_control.test_send(endpoint_id)
        except WebhookConfigError as exc:
            raise _err(exc) from exc

    @router.post("/api/v1/webhooks/test")
    def test_unsaved_webhook(request: Request, body: dict) -> dict:
        """对未保存的表单做测试发送：不必先保存一个可能配错的端点。"""
        require_admin(request)
        try:
            return webhook_control.test_send_preview(body)
        except (WebhookConfigError, TemplateValueError) as exc:
            raise _translate(exc) from exc

    # ---------- MT Photos 预设辅助 ----------

    @router.post("/api/v1/webhooks/mtphotos/galleries")
    def mtphotos_galleries(request: Request, body: dict) -> dict:
        require_admin(request)
        try:
            return webhook_control.mtphotos_galleries(body)
        except WebhookConfigError as exc:
            raise _err(exc) from exc

    app.include_router(router)


def _translate(exc: Exception) -> ApiError:
    if isinstance(exc, WebhookConfigError):
        return _err(exc)
    return ApiError(422, "VALIDATION", f"invalid template: {exc}")
