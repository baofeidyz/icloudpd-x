"""运行设置（白名单校验；download_workers/调度即时生效）。"""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Request

from backend.app.api.common import (
    ApiContext,
    ApiError,
)

logger = logging.getLogger(__name__)


def register(app, ctx: ApiContext):
    """注册本域路由（order-preserving；body 与拆分前逐字一致）。"""
    container = ctx.container
    scheduler = ctx.scheduler
    require_admin = ctx.require_admin
    telegram_control = getattr(ctx, "telegram_control", None)

    router = APIRouter()

    _SETTINGS_WHITELIST = {
        "download_workers": (1, 3),
        "confirmation_scan_interval_minutes": (1, 1440),
        "min_verify_level": None,
        "ui_language": None,  # WebUI 语种：Telegram 命令菜单说明跟随（值域单独校验）
    }

    # ---------- 设置 ----------

    _UI_LANGUAGES = {"zh-Hans", "zh-Hant", "en", "ja", "ko"}

    @router.get("/api/v1/settings")
    def get_settings(request: Request) -> dict:
        require_admin(request)
        from backend.app.persistence.models import Setting

        with container.session_factory() as session:
            from sqlalchemy import select

            rows = session.scalars(select(Setting)).all()
            # value 落库为 JSON 编码；返回给前端前解析回真实类型（数字/布尔）
            parsed: dict = {}
            for r in rows:
                if r.key in {"daily_scan_enabled", "scrub_interval_days"}:
                    continue
                try:
                    parsed[r.key] = json.loads(r.value)
                except (TypeError, ValueError):
                    parsed[r.key] = r.value
            return parsed

    @router.patch("/api/v1/settings")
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
            if key == "ui_language" and value not in _UI_LANGUAGES:
                raise ApiError(400, "VALIDATION", f"ui_language must be one of {sorted(_UI_LANGUAGES)}")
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
        # WebUI 语种变更即时生效：Telegram 命令菜单说明跟随页面语言
        if "ui_language" in body and telegram_control is not None:
            try:
                telegram_control.refresh_commands()
            except Exception:  # noqa: BLE001 —— 设置已落库，菜单刷新失败不回滚响应
                logger.exception("refreshing telegram command menu after language change failed")
        if scheduler is not None and "confirmation_scan_interval_minutes" in body:
            try:
                scheduler.apply_settings()
            except Exception:  # noqa: BLE001 —— 设置已落库，生效失败不回滚响应
                logger.exception("applying scheduler settings after PATCH failed")
        return {"status": "updated"}
    app.include_router(router)
