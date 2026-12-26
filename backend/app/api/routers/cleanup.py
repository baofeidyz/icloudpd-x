"""Admin-only inventory and single-asset removal."""

from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from backend.app.api.common import ApiContext, ApiError
from backend.app.service.cleanup import CleanupError, inventory, remove_asset

RecordId = Annotated[int, Field(gt=0, le=2**63 - 1)]
Locale = Literal["zh-Hans", "zh-Hant", "en", "ja", "ko"]
PHRASES = {
    "zh-Hans": "我已备份确认删除",
    "zh-Hant": "我已備份確認刪除",
    "en": "I have backed up and confirm deletion",
    "ja": "バックアップ済みであることを確認し、削除します",
    "ko": "백업을 완료했으며 삭제를 확인합니다",
}


class Removal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    account_id: RecordId
    scan_id: RecordId
    asset_id: RecordId
    resource_id: RecordId
    locale: Locale
    confirmation: str


def register(app, ctx: ApiContext):
    router = APIRouter(prefix="/api/v1/cleanup")

    @router.get("")
    def files(
        request: Request,
        account_id: RecordId,
        locale: Locale,
        page: int = Query(1, ge=1, le=100_000_000),
        page_size: int = Query(50, ge=1, le=100),
        order: Literal["asc", "desc"] = "desc",
        q: str = Query("", max_length=512),
        min_bytes: int = Query(0, ge=0, le=2**63 - 1),
    ):
        ctx.require_admin(request)
        if ctx.container.runtime_for(account_id) is None:
            raise ApiError(404, "NOT_FOUND", "Account not found")
        return {
            "phrase": PHRASES[locale],
            **inventory(ctx.container, account_id, page, page_size, order, q, min_bytes),
        }

    @router.get("/camera")
    def camera(
        request: Request,
        response: Response,
        account_id: RecordId,
        scan_id: RecordId,
        asset_id: RecordId,
        resource_id: RecordId,
    ):
        from backend.app.service.cleanup import preview_source

        ctx.require_admin(request)
        response.headers["Cache-Control"] = "private, no-store"
        try:
            adapter, resource, _, route, external_id = preview_source(
                ctx.container, account_id, scan_id, asset_id, resource_id
            )
        except CleanupError as exc:
            raise ApiError(404, exc.code, str(exc)) from exc
        try:
            return {"camera": adapter.cleanup_camera(route, external_id, resource.external_resource_key)}
        except Exception:
            raise ApiError(502, "CAMERA_UNAVAILABLE", "Camera metadata unavailable") from None

    @router.get("/preview")
    def preview(
        request: Request,
        account_id: RecordId,
        scan_id: RecordId,
        asset_id: RecordId,
        resource_id: RecordId,
        variant: Literal["local", "rendition", "original", "thumbnail"] = "local",
    ):
        from backend.app.api.preview import media_response
        from backend.app.service.cleanup import preview_source

        ctx.require_admin(request)
        try:
            source = preview_source(ctx.container, account_id, scan_id, asset_id, resource_id)
        except CleanupError as exc:
            raise ApiError(404, exc.code, str(exc)) from exc
        return media_response(request.headers.get("range"), *source, variant=variant)

    @router.post("")
    def move(request: Request, body: Removal):
        ctx.require_admin(request)
        if body.confirmation != PHRASES[body.locale]:
            raise ApiError(400, "CONFIRMATION_REQUIRED", "Exact confirmation required")
        try:
            remove_asset(
                ctx.container, body.account_id, body.scan_id, body.asset_id, body.resource_id
            )
        except CleanupError as exc:
            raise ApiError(409, exc.code, str(exc)) from exc
        return {"status": "moved"}

    app.include_router(router)
