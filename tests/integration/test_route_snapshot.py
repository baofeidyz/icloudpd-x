"""REST API 路由快照（api-router-split）：拆分前固化的契约清单。

守护规则：任何路由新增/删除/路径或认证依赖变更都必须显式更新本清单——
防止 Router 拆分时静默丢路由或改变认证依赖。依赖为路由上的
Depends callable 函数名（require_admin 等）。
"""

from __future__ import annotations

import pytest

from backend.app.adapters.fake.adapter import (
    FakeAdapter,
    FakeAssetSpec,
    FakeFaults,
    FakeResourceSpec,
)
from backend.app.api.app import create_app
from backend.app.service import ServiceContainer

ROUTE_SNAPSHOT = [
 ["GET", "/api/v1/dashboard/history/{kind}", []],
 ["GET", "/api/v1/sync/preview", []],
 ["GET", "/api/v1/verifications/history", []],
 ["GET", "/api/v1/verifications/{run_id}", []],
 ["GET", "/api/v1/verifications/{run_id}/findings", []],
 ["GET", "/api/v1/verifications/{run_id}/export", []],

 ["GET", "/api/v1/cleanup", []],
 ["GET", "/api/v1/cleanup/camera", []],
 ["GET", "/api/v1/cleanup/preview", []],
 ["POST", "/api/v1/cleanup", []],
 [
  "GET",
  "/api/v1/accounts",
  []
 ],
 [
  "POST",
  "/api/v1/accounts",
  []
 ],
 [
  "POST",
  "/api/v1/accounts/{account_id}/icloud",
  []
 ],
 [
  "POST",
  "/api/v1/auth/2sa",
  []
 ],
 [
  "GET",
  "/api/v1/auth/2sa/devices",
  []
 ],
 [
  "POST",
  "/api/v1/auth/2sa/send",
  []
 ],
 [
  "POST",
  "/api/v1/auth/change-password",
  []
 ],
 [
  "GET",
  "/api/v1/auth/csrf",
  []
 ],
 [
  "POST",
  "/api/v1/auth/icloud",
  []
 ],
 [
  "POST",
  "/api/v1/auth/login",
  []
 ],
 [
  "POST",
  "/api/v1/auth/logout",
  []
 ],
 [
  "GET",
  "/api/v1/auth/mfa",
  []
 ],
 [
  "POST",
  "/api/v1/auth/mfa",
  []
 ],
 [
  "POST",
  "/api/v1/auth/passkey/login",
  []
 ],
 [
  "GET",
  "/api/v1/auth/passkey/login-options",
  []
 ],
 [
  "POST",
  "/api/v1/auth/passkeys/delete",
  []
 ],
 [
  "POST",
  "/api/v1/auth/passkeys/register",
  []
 ],
 [
  "POST",
  "/api/v1/auth/passkeys/register/options",
  []
 ],
 [
  "POST",
  "/api/v1/auth/passkeys/rename",
  []
 ],
 [
  "GET",
  "/api/v1/auth/phones",
  []
 ],
 [
  "POST",
  "/api/v1/auth/setup",
  []
 ],
 [
  "GET",
  "/api/v1/auth/setup-required",
  []
 ],
 [
  "POST",
  "/api/v1/auth/sms",
  []
 ],
 [
  "GET",
  "/api/v1/auth/status",
  []
 ],
 [
  "POST",
  "/api/v1/auth/totp/confirm",
  []
 ],
 [
  "POST",
  "/api/v1/auth/totp/disable",
  []
 ],
 [
  "POST",
  "/api/v1/auth/totp/setup",
  []
 ],
 [
  "GET",
  "/api/v1/events",
  []
 ],
 [
  "GET",
  "/api/v1/fs/browse",
  []
 ],
 [
  "POST",
  "/api/v1/fs/mkdir",
  []
 ],
 [
  "PUT",
  "/api/v1/fs/rename",
  []
 ],
 [
  "POST",
  "/api/v1/migrations/preview",
  []
 ],
 [
  "POST",
  "/api/v1/migrations/{migration_id}/apply",
  []
 ],
 [
  "GET",
  "/api/v1/resources",
  []
 ],
 [
  "POST",
  "/api/v1/scans",
  []
 ],
 [
  "GET",
  "/api/v1/scans/logs",
  []
 ],
 [
  "GET",
  "/api/v1/scans/{scan_id}",
  []
 ],
 [
  "GET",
  "/api/v1/scope",
  []
 ],
 [
  "PUT",
  "/api/v1/scope",
  []
 ],
 [
  "GET",
  "/api/v1/scope/options",
  []
 ],
 [
  "GET",
  "/api/v1/photo-size",
  []
 ],
 [
  "PUT",
  "/api/v1/photo-size",
  []
 ],
 [
  "GET",
  "/api/v1/settings",
  []
 ],
 [
  "PATCH",
  "/api/v1/settings",
  []
 ],
 [
  "GET",
  "/api/v1/status",
  []
 ],
 [
  "GET",
  "/api/v1/storage-layout",
  []
 ],
 [
  "PUT",
  "/api/v1/storage-layout",
  []
 ],
 [
  "POST",
  "/api/v1/sync/pause",
  []
 ],
 [
  "POST",
  "/api/v1/sync/resume",
  []
 ],
 [
  "POST",
  "/api/v1/sync/start",
  []
 ],
 [
  "POST",
  "/api/v1/tailscale/login",
  []
 ],
 [
  "GET",
  "/api/v1/tailscale/login/poll",
  []
 ],
 [
  "POST",
  "/api/v1/tailscale/logout",
  []
 ],
 [
  "POST",
  "/api/v1/tailscale/serve",
  []
 ],
 [
  "GET",
  "/api/v1/tailscale/status",
  []
 ],
 [
  "GET",
  "/api/v1/tasks",
  []
 ],
 [
  "POST",
  "/api/v1/tasks/retry-failed",
  []
 ],
 [
  "POST",
  "/api/v1/tasks/{task_id}/retry",
  []
 ],
 [
  "PUT",
  "/api/v1/telegram/config",
  []
 ],
 [
  "POST",
  "/api/v1/telegram/config/migrate",
  []
 ],
 [
  "GET",
  "/api/v1/telegram/pending_chats",
  []
 ],
 [
  "POST",
  "/api/v1/telegram/pending_chats/{chat_id}",
  []
 ],
 [
  "GET",
  "/api/v1/telegram/status",
  []
 ],
 [
  "POST",
  "/api/v1/telegram/test",
  []
 ],
 [
  "GET",
  "/api/v1/webhooks",
  []
 ],
 [
  "POST",
  "/api/v1/webhooks",
  []
 ],
 [
  "GET",
  "/api/v1/webhooks/meta",
  []
 ],
 [
  "POST",
  "/api/v1/webhooks/mtphotos/galleries",
  []
 ],
 [
  "POST",
  "/api/v1/webhooks/test",
  []
 ],
 [
  "DELETE",
  "/api/v1/webhooks/{endpoint_id}",
  []
 ],
 [
  "PATCH",
  "/api/v1/webhooks/{endpoint_id}",
  []  # 仅 enabled
 ],
 [
  "PUT",
  "/api/v1/webhooks/{endpoint_id}",
  []
 ],
 [
  "POST",
  "/api/v1/webhooks/{endpoint_id}/test",
  []
 ],
 [
  "GET",
  "/api/v1/verifications",
  []
 ],
 [
  "POST",
  "/api/v1/verifications",
  []
 ],
 [
  "GET",
  "/docs",
  []
 ],
 [
  "GET",
  "/docs/oauth2-redirect",
  []
 ],
 [
  "GET",
  "/health/live",
  []
 ],
 [
  "GET",
  "/health/ready",
  []
 ],
 [
  "GET",
  "/openapi.json",
  []
 ],
 [
  "GET",
  "/redoc",
  []
 ]
]


@pytest.fixture()
def app_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("ICLOUD_BACKUP_DB", str(tmp_path / "snap.db"))
    adapter = FakeAdapter(
        [
            FakeAssetSpec(
                asset_id=f"a{i}",
                resources=[FakeResourceSpec(key=f"r{i}", version="v1", size=512)],
            )
            for i in range(5)
        ],
        faults=FakeFaults(require_mfa=True),
        page_size=3,
    )
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'snap.db'}",
        adapter=adapter,
        storage_root_path=str(tmp_path / "photos"),
    )
    container.bootstrap_account()
    app = create_app(container)
    # FastAPI 0.165 的 include_router 产生惰性 _IncludedRouter 包装：
    # 展开 original_router 才能枚举 (method, path, dependencies)
    routes = []

    def collect(route_obj, prefix=""):
        methods = getattr(route_obj, "methods", None)
        if methods:
            dependant = getattr(route_obj, "dependant", None)
            deps = (
                sorted({dep.call.__name__ for dep in dependant.dependencies})
                if dependant
                else []
            )
            for m in sorted(methods - {"HEAD", "OPTIONS"}):
                routes.append([m, prefix + route_obj.path, deps])
            return
        inner = getattr(route_obj, "original_router", None)
        if inner is not None:
            for sub in inner.routes:
                collect(sub, prefix)
        router_obj = getattr(route_obj, "router", None)
        if router_obj is not None and inner is None:
            for sub in router_obj.routes:
                collect(sub, prefix)

    for r in app.routes:
        collect(r)
    return routes


def test_routes_match_golden_snapshot(app_routes):
    """(method, path, dependencies) 集合与拆分前 golden 逐一相等。"""
    got = sorted(app_routes, key=lambda x: (x[1], x[0]))
    want = sorted(ROUTE_SNAPSHOT, key=lambda x: (x[1], x[0]))
    assert got == want


def test_no_duplicate_method_path(app_routes):
    seen = [(m, p) for m, p, _ in app_routes]
    assert len(seen) == len(set(seen)), "路由重复注册"
