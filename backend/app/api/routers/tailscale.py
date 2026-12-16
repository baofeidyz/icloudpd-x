"""Tailscale 管理（change: web-tailscale-login）。"""

from __future__ import annotations

from fastapi import APIRouter, Request

from backend.app.api.common import (
    ApiContext,
    ApiError,
    ServeBody,
)
from backend.app.tailscale import TailscaleError


def _ts_error(exc: TailscaleError) -> ApiError:
    return ApiError(exc.status, exc.code, exc.message)


def register(app, ctx: ApiContext):
    """注册本域路由（order-preserving；body 与拆分前逐字一致）。"""
    ts = ctx.ts
    require_admin = ctx.require_admin

    router = APIRouter()

    def ts_error(exc: TailscaleError) -> ApiError:
        return ApiError(exc.status, exc.code, exc.message)

    @router.get("/api/v1/tailscale/status")
    def tailscale_status(request: Request) -> dict:
        require_admin(request)
        try:
            return ts.status()
        except TailscaleError as exc:
            raise ts_error(exc) from exc

    @router.post("/api/v1/tailscale/login", status_code=202)
    def tailscale_login(request: Request) -> dict:
        require_admin(request)
        try:
            return ts.start_login()
        except TailscaleError as exc:
            raise ts_error(exc) from exc

    @router.get("/api/v1/tailscale/login/poll")
    def tailscale_login_poll(request: Request) -> dict:
        require_admin(request)
        try:
            return ts.poll_login()
        except TailscaleError as exc:
            raise ts_error(exc) from exc

    @router.post("/api/v1/tailscale/logout")
    def tailscale_logout(request: Request) -> dict:
        require_admin(request)
        try:
            return ts.logout()
        except TailscaleError as exc:
            raise ts_error(exc) from exc

    @router.post("/api/v1/tailscale/serve")
    def tailscale_serve(request: Request, body: ServeBody) -> dict:
        require_admin(request)
        try:
            return ts.set_serve(body.enabled)
        except TailscaleError as exc:
            raise ts_error(exc) from exc
    app.include_router(router)
