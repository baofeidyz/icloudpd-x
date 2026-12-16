"""旧 icloudpd 目录迁移：preview / apply（spec §10）。"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Request

from backend.app.api.common import (
    ApiContext,
    ApiError,
)


def register(app, ctx: ApiContext):
    """注册本域路由（order-preserving；body 与拆分前逐字一致）。"""
    container = ctx.container
    require_admin = ctx.require_admin

    router = APIRouter()

    @router.post("/api/v1/migrations/preview", status_code=202)
    def migration_preview(request: Request, body: dict) -> dict:
        """只读 dry-run（spec §10）：LegacyDirectoryScanner 扫描旧目录并落库候选。"""
        require_admin(request)
        from dataclasses import asdict

        from sqlalchemy import select

        from backend.app.migration.scanner import LegacyDirectoryScanner
        from backend.app.persistence.models import MigrationCandidate

        path = str(body.get("path", "")).strip()
        if not path:
            raise ApiError(400, "VALIDATION", "path required")
        scanner = LegacyDirectoryScanner(container.session_factory, legacy_root=path)
        try:
            counts = scanner.preview()
        except ValueError as exc:
            raise ApiError(400, "VALIDATION", str(exc)) from exc

        migration_id = f"mig-{uuid.uuid4().hex[:12]}"
        # root 过滤（multi-account 波次记录项）：候选/登记表仅限本次请求的 legacy root，
        # 多 root 并存时不把其他 root 的候选混进列表（跨 root apply 的硬防护在 scanner）
        from pathlib import Path as _Path

        root_key = str(_Path(path))
        with container.session_factory() as session:
            candidates = session.scalars(
                select(MigrationCandidate).where(MigrationCandidate.legacy_root == root_key)
            ).all()
            candidate_ids = [c.id for c in candidates]
            container.migration_previews[migration_id] = {
                "path": path,
                "candidate_ids": candidate_ids,
            }
        return {
            "status": "preview_complete",
            "migration_id": migration_id,
            "path": path,
            "counts": asdict(counts),
            "candidates": [
                {
                    "id": c.id,
                    "resource_id": c.resource_id,
                    "relative_path": c.relative_path,
                    "match_level": c.match_level,
                    "state": c.state,
                    "reason": c.reason,
                }
                for c in candidates
            ],
        }

    @router.post("/api/v1/migrations/{migration_id}/apply", status_code=202)
    def migration_apply(request: Request, migration_id: str, body: dict | None = None) -> dict:
        """用户确认后纳管 CONTENT_VERIFIED 候选（只读纳管，不移动/不删除旧文件）。"""
        require_admin(request)
        from backend.app.migration.scanner import LegacyDirectoryScanner

        preview = container.migration_previews.get(migration_id)
        if preview is None:
            raise ApiError(404, "NOT_FOUND", "migration preview not found")
        body = body or {}
        candidate_ids = body.get("candidate_ids") or preview["candidate_ids"]
        storage_root_id = int(body.get("storage_root_id", container.storage_root_id))
        try:
            ids = [int(cid) for cid in candidate_ids]
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "VALIDATION", f"bad candidate_ids: {exc}") from exc
        scanner = LegacyDirectoryScanner(container.session_factory, legacy_root=preview["path"])
        try:
            applied = scanner.apply_confirmed(ids, storage_root_id)
        except ValueError as exc:
            raise ApiError(400, "VALIDATION", str(exc)) from exc
        return {"status": "applied", "migration_id": migration_id, "applied": applied}

    # ---------- 设置 ----------

    _SETTINGS_WHITELIST = {
        "download_workers": (1, 3),
        "daily_scan_enabled": None,
        "confirmation_scan_interval_minutes": (1, 1440),
        "scrub_interval_days": (1, 365),
        "min_verify_level": None,
    }
    app.include_router(router)
