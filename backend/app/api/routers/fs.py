"""服务端目录浏览（自托管目录选择器）：白名单根内 browse/mkdir/rename。"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request

from backend.app.api.common import (
    ApiContext,
    ApiError,
)


def register(app, ctx: ApiContext):
    """注册本域路由（order-preserving；body 与拆分前逐字一致）。"""
    container = ctx.container
    require_admin = ctx.require_admin

    router = APIRouter()
    def _fs_allowed_roots() -> list:
        """目录浏览器白名单根（security-contract-fixes D7）：

        - PHOTOS_DIR（含每账号 storage 子目录，天然在根之下）；
        - 管理员已授权迁移预览的 legacy root（迁移页选择目录时需可浏览）。
        """
        from pathlib import Path as _Path

        roots = [_Path(container.storage_root_path).resolve()]
        for preview in container.migration_previews.values():
            legacy = _Path(str(preview.get("path", "")))
            if legacy.is_absolute():
                roots.append(legacy.resolve())
        return roots

    def _fs_ensure_allowed(path) -> None:  # noqa: ANN001
        """路径必须落在白名单根内（相对根或根自身），否则 403。"""
        for root in _fs_allowed_roots():
            if path == root or root in path.parents:
                return
        raise ApiError(403, "FORBIDDEN", "path outside allowed storage roots")

    @router.get("/api/v1/fs/browse")
    def fs_browse(request: Request, path: str | None = Query(None)) -> dict:
        """服务端目录浏览（自托管目录选择器）：列出给定目录下的子目录。

        仅管理员可用；只列目录名，绝不读取文件内容。默认起点：备份根目录。
        可浏览范围限定白名单根（PHOTOS_DIR + 已授权迁移 legacy root），越界 403。
        """
        require_admin(request)
        from pathlib import Path as _Path

        start = _Path(path) if path else _Path(container.storage_root_path)
        if not start.is_absolute():
            raise ApiError(400, "VALIDATION", "path must be absolute")
        start = start.resolve()
        _fs_ensure_allowed(start)
        if not start.is_dir():
            raise ApiError(404, "NOT_FOUND", "directory does not exist")
        entries = []
        try:
            for child in sorted(start.iterdir(), key=lambda p: p.name):
                if child.is_dir() and not child.name.startswith("."):
                    entries.append({"name": child.name, "path": str(child)})
        except PermissionError:
            pass
        # 向上导航不越界：父目录在白名单根外时不再提供（前端无法逃出白名单）
        parent = None
        if start.parent != start:
            for root in _fs_allowed_roots():
                if start.parent == root or root in start.parent.parents:
                    parent = str(start.parent)
                    break
        return {
            "path": str(start),
            "parent": parent,
            "entries": entries[:500],
        }

    def _fs_safe_name(name: str | None) -> str:
        """校验目录浏览器传入的新目录名：禁止路径分隔符与相对引用，防止越出浏览范围。"""
        clean = (name or "").strip()
        if not clean or clean in {".", ".."} or "/" in clean or "\\" in clean or "\x00" in clean:
            raise ApiError(400, "VALIDATION", "invalid directory name")
        return clean

    @router.post("/api/v1/fs/mkdir")
    def fs_mkdir(request: Request, body: dict) -> dict:
        """目录浏览器内新建子目录。仅管理员；只创建目录，不写文件。"""
        require_admin(request)
        from pathlib import Path as _Path

        target = _Path(body.get("path") or "")
        if not target.is_absolute():
            raise ApiError(400, "VALIDATION", "path must be absolute")
        target = (target / _fs_safe_name(body.get("name"))).resolve()
        _fs_ensure_allowed(target)
        if target.exists():
            raise ApiError(409, "CONFLICT", "directory already exists")
        try:
            target.mkdir(parents=False)
        except FileNotFoundError as exc:
            raise ApiError(404, "NOT_FOUND", "parent directory does not exist") from exc
        except PermissionError as exc:
            raise ApiError(403, "FORBIDDEN", "permission denied") from exc
        return {"path": str(target), "name": target.name}

    @router.put("/api/v1/fs/rename")
    def fs_rename(request: Request, body: dict) -> dict:
        """目录浏览器内重命名子目录（仅改目录名，不移动位置）。仅管理员。"""
        require_admin(request)
        from pathlib import Path as _Path

        target = _Path(body.get("path") or "")
        if not target.is_absolute():
            raise ApiError(400, "VALIDATION", "path must be absolute")
        target = target.resolve()
        _fs_ensure_allowed(target)
        if not target.is_dir():
            raise ApiError(404, "NOT_FOUND", "directory does not exist")
        dest = target.with_name(_fs_safe_name(body.get("name")))
        if dest.exists():
            raise ApiError(409, "CONFLICT", "directory already exists")
        try:
            target.rename(dest)
        except PermissionError as exc:
            raise ApiError(403, "FORBIDDEN", "permission denied") from exc
        return {"path": str(dest), "name": dest.name}
    app.include_router(router)
