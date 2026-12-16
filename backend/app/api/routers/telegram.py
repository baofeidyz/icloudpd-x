"""Telegram 渠道管理（change: telegram-webui-channel）。

契约：token 永不回传（尾 4 位掩码）；配置三层优先级 env > store > 旧文件；
全部端点挂 require_admin，错误走统一 ApiError 信封且消息不含 token。"""

from __future__ import annotations

from fastapi import APIRouter, Request

from backend.app.api.common import (
    ApiContext,
    ApiError,
    TelegramConfigBody,
    TelegramPendingActionBody,
    TelegramTestBody,
)
from backend.app.channel.control import TelegramControlError
from backend.app.channel.telegram import mask_token


def _tg_error(exc: TelegramControlError) -> ApiError:
    return ApiError(exc.status, exc.code, exc.message)


def register(app, ctx: ApiContext):
    """注册本域路由（order-preserving；body 与拆分前逐字一致）。"""
    telegram_control = ctx.telegram_control
    require_admin = ctx.require_admin

    router = APIRouter()

    def tg_error(exc: TelegramControlError) -> ApiError:
        return ApiError(exc.status, exc.code, exc.message)

    @router.get("/api/v1/telegram/status")
    def telegram_status(request: Request) -> dict:
        require_admin(request)
        return telegram_control.status()

    @router.put("/api/v1/telegram/config")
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

    @router.post("/api/v1/telegram/config/migrate")
    def telegram_migrate(request: Request) -> dict:
        """旧明文文件迁移：写 store、删文件（删除失败仅警告）；无可迁移内容 → 409。"""
        require_admin(request)
        try:
            return telegram_control.migrate_legacy()
        except TelegramControlError as exc:
            raise tg_error(exc) from exc

    @router.post("/api/v1/telegram/test")
    def telegram_test(request: Request, body: TelegramTestBody) -> dict:
        """测试消息：指定（须在 allowed 列表）或全部 allowed chat；无目标 → 明确失败。"""
        require_admin(request)
        try:
            return telegram_control.test_message(body.chat_id)
        except TelegramControlError as exc:
            raise tg_error(exc) from exc

    @router.get("/api/v1/telegram/pending_chats")
    def telegram_pending_chats(request: Request) -> list[dict]:
        require_admin(request)
        return telegram_control.pending_chats()

    @router.post("/api/v1/telegram/pending_chats/{chat_id}")
    def telegram_resolve_pending(request: Request, chat_id: int, body: TelegramPendingActionBody) -> dict:
        require_admin(request)
        try:
            return telegram_control.resolve_pending(chat_id, body.action.strip().lower())
        except TelegramControlError as exc:
            raise tg_error(exc) from exc
    app.include_router(router)
