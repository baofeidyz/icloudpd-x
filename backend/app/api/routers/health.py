"""健康检查（等待 2FA/限流/失败任务不误判，spec §13）。"""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter

from backend.app.api.common import (
    ApiContext,
)


def register(app, ctx: ApiContext):
    """注册本域路由（order-preserving；body 与拆分前逐字一致）。"""
    container = ctx.container

    router = APIRouter()

    @router.get("/health/live")
    def health_live() -> dict:
        return {"status": "alive", "time": datetime.now(UTC).isoformat()}

    @router.get("/health/ready")
    def health_ready() -> dict:
        from sqlalchemy import text

        try:
            with container.session_factory() as session:
                session.execute(text("SELECT 1"))
            db_ok = True
        except Exception:  # noqa: BLE001
            db_ok = False
        return {"status": "ready" if db_ok else "degraded", "database": db_ok}
    app.include_router(router)
