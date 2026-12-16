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

    router = APIRouter()

    _SETTINGS_WHITELIST = {
        "download_workers": (1, 3),
        "daily_scan_enabled": None,
        "confirmation_scan_interval_minutes": (1, 1440),
        "scrub_interval_days": (1, 365),
        "min_verify_level": None,
    }

    # ---------- 设置 ----------

    _SETTINGS_WHITELIST = {
        "download_workers": (1, 3),
        "daily_scan_enabled": None,
        "confirmation_scan_interval_minutes": (1, 1440),
        "scrub_interval_days": (1, 365),
        "min_verify_level": None,
    }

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
        # 调度设置即时生效：重排 daily-scan / scrub 任务、更新确认扫描延迟
        if scheduler is not None:
            try:
                scheduler.apply_settings()
            except Exception:  # noqa: BLE001 —— 设置已落库，生效失败不回滚响应
                logger.exception("applying scheduler settings after PATCH failed")
        return {"status": "updated"}
    app.include_router(router)
