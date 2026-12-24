"""备份范围与存储布局配置（按库 / 相簿选择）。"""

from __future__ import annotations

import json

from fastapi import APIRouter, Request

from backend.app.api.common import (
    ApiContext,
    ApiError,
)
from backend.app.domain.photo_size import (
    ALLOWED_PHOTO_SIZES,
    is_valid_photo_sizes,
    normalize_photo_sizes,
    photo_size_setting_key,
)


def register(app, ctx: ApiContext):
    """注册本域路由（order-preserving；body 与拆分前逐字一致）。"""
    container = ctx.container
    require_admin = ctx.require_admin

    router = APIRouter()

    @router.get("/api/v1/photo-size")
    def get_photo_size(request: Request, account_id: int | None = None) -> dict:
        """备份照片版本（photo_size，按账号）：对齐上游 icloudpd PHOTO_SIZE。"""
        require_admin(request)
        runtime = ctx.scope_runtime(account_id)
        return {
            "account_id": runtime.account_id,
            "sizes": container._photo_sizes_ui(runtime.account_id),
            "edited_policy": container.edited_policy(runtime.account_id),
        }

    @router.put("/api/v1/photo-size")
    def update_photo_size(request: Request, body: dict) -> dict:
        """保存账号的照片版本集合；original 恒纳管。存量文件不动，需重新扫描生效。"""
        require_admin(request)
        runtime = ctx.scope_runtime(body.get("account_id"))
        sizes = body.get("sizes")
        if not is_valid_photo_sizes(sizes):
            raise ApiError(
                400,
                "VALIDATION",
                f"sizes must be a non-empty subset of {list(ALLOWED_PHOTO_SIZES)}",
            )
        normalized = normalize_photo_sizes(sizes)
        from backend.app.persistence.models import Setting

        with container.session_factory() as session, session.begin():
            # The page only has the "adjusted" checkbox; the stored row then follows it.
            # A caller may still name a policy explicitly (the API accepts all three).
            policy = body.get("edited_policy")
            if policy is None:
                policy = "keep" if "adjusted" in normalized else "original"
            if policy not in ("original", "keep", "update"):
                raise ApiError(400, "VALIDATION", "invalid edited policy")
            if "adjusted" not in normalized:
                policy = "original"
            session.merge(Setting(key=f"edited_policy:{runtime.account_id}", value=policy))
            key = photo_size_setting_key(runtime.account_id)
            row = session.get(Setting, key)
            payload = json.dumps(normalized)
            if row is None:
                session.add(Setting(key=key, value=payload))
            else:
                row.value = payload
        return {"account_id": runtime.account_id, "sizes": normalized, "edited_policy":policy}

    @router.get("/api/v1/scope/options")
    def scope_options(request: Request, account_id: int | None = None) -> dict:
        """范围菜单：可枚举的库 / 相簿 + 当前选择（脱敏，无凭据）。"""
        require_admin(request)
        runtime = ctx.scope_runtime(account_id)
        adapter = runtime.adapter or container.adapter
        options_getter = getattr(adapter, "list_scope_options", None)
        if options_getter is None:
            raise ApiError(409, "ADAPTER_UNSUPPORTED", "adapter does not support scope enumeration")
        try:
            options = options_getter()
        except Exception as exc:  # noqa: BLE001 —— 整体枚举失败也要给出可用菜单
            options = [
                {
                    "route": "library",
                    "label": "个人图库（全部照片）",
                    "scope": "personal",
                    "supported": True,
                },
                {
                    "route": "unknown",
                    "label": "枚举失败",
                    "scope": "unknown",
                    "supported": False,
                    "detail": f"{type(exc).__name__}",
                },
            ]
        return {
            "account_id": runtime.account_id,
            "options": options,
            "current": container.get_scope_config(runtime.account_id),
        }

    @router.get("/api/v1/scope")
    def get_scope(request: Request, account_id: int | None = None) -> dict:
        require_admin(request)
        runtime = ctx.scope_runtime(account_id)
        return {
            "account_id": runtime.account_id,
            "config": container.get_scope_config(runtime.account_id),
        }

    @router.get("/api/v1/storage-layout")
    def get_storage_layout(request: Request, account_id: int | None = None) -> dict:
        """备份目录布局：个人/共享目录的绝对路径 + 目录结构。"""
        require_admin(request)
        runtime = ctx.scope_runtime(account_id)
        layout = container.get_layout_config(runtime.account_id)
        return {
            "account_id": runtime.account_id,
            "personal_dir": layout["personal_dir"],
            "shared_dir": layout["shared_dir"],
            "dir_structure": layout["dir_structure"],
            "dir_template": layout.get("dir_template", ""),
        }

    @router.put("/api/v1/storage-layout")
    def update_storage_layout(request: Request, body: dict) -> dict:
        """保存备份目录布局（绝对路径，来自目录浏览器）。存量文件不动。

        目录真正变化时同样清空下载计划（新下载将按新目录重建）；
        配置未变化则不做任何动作，也无需重新扫描。
        """
        require_admin(request)
        runtime = ctx.scope_runtime(body.get("account_id"))
        before = container.get_layout_config(runtime.account_id)
        config = container.set_layout_config(
            runtime.account_id,
            {
                "personal_dir": body.get("personal_dir"),
                "shared_dir": body.get("shared_dir"),
                "dir_structure": body.get("dir_structure"),
                "dir_template": body.get("dir_template"),
            },
        )
        public = {k: v for k, v in config.items() if not k.endswith("_root_id")}
        changed = any(before.get(k) != public.get(k) for k in public)
        # 计划清空：让剩余下载按新目录重建（已 VERIFIED 的不动，存量文件不重下）
        cancelled = container.cancel_pending_tasks(runtime.account_id) if changed else 0
        # 目录/结构变更 → 同步自动暂停（同 scope：变更后由用户显式恢复）
        if changed:
            container.sync_control.set_paused(True)
        return {
            "account_id": runtime.account_id,
            "config": public,
            "requires_rescan": False,
            "plan_cancelled": cancelled,
            "sync_paused": container.sync_control.is_paused(),
        }

    @router.put("/api/v1/scope")
    def update_scope(request: Request, body: dict) -> dict:
        """保存范围配置。

        配置真正变化时：清空该账号整个下载计划（旧计划按旧范围排队，不再可信），
        重新扫描 + 开始同步后按新范围重建；配置未变化则不做任何动作。
        未选中库的已下载文件在重新扫描后标记为范围外（不删除）。
        """
        require_admin(request)
        runtime = ctx.scope_runtime(body.get("account_id"))
        incoming = {
            "personal_mode": body.get("personal_mode", "all"),
            "personal_albums": body.get("personal_albums", []),
            "shared_libraries": body.get("shared_libraries", []),
        }
        # 空范围拒绝：一个库都不选的"备份"是撒谎（诚实原则）
        from backend.app.domain.backup_scope import scope_targets as _scope_targets

        if not _scope_targets(incoming):
            raise ApiError(
                400,
                "VALIDATION",
                "backup scope is empty: select at least one library (personal or shared)",
            )
        before = container.get_scope_config(runtime.account_id)
        config = container.set_scope_config(runtime.account_id, incoming)
        changed = config != before
        # 计划清空：旧范围入队的任务会被 worker 照常下载，与用户意图矛盾
        cancelled = container.cancel_pending_tasks(runtime.account_id) if changed else 0
        # 范围变更 → 同步自动暂停：旧计划已清空，重新扫描后由用户显式「开始备份」
        # 恢复（sync/start 会自动解除暂停，不会出现点了开始却没反应的死锁）
        if changed:
            container.sync_control.set_paused(True)
        return {
            "account_id": runtime.account_id,
            "config": config,
            "requires_rescan": changed,
            "plan_cancelled": cancelled,
            "cancelled_out_of_scope_tasks": cancelled,
            "sync_paused": container.sync_control.is_paused(),
        }

    app.include_router(router)
