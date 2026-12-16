"""Fake Adapter —— 按审计结论建模上游行为的确定性模拟实现。

用途：在无真实 iCloud 账号的里程碑（M1/M2/M4/M5）支撑全部领域逻辑与故障注入测试。
**模拟测试不构成真实兼容性证明**（spec §2）；真实语义以 docs/upstream-audit.md 为准。

确定性设计：每个资源的字节内容由 (key, version, size) 决定 —— 下载结果可复现，
SHA-256 可预先计算，支撑迁移比对与"同名同大小不同内容"场景。
"""

from __future__ import annotations

import hashlib
import itertools
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from backend.app.adapters.base import (
    AdapterError,
    AuthRequiredError,
    DownloadURLExpiredError,
    PaginationProtocolError,
    RateLimitedError,
)
from backend.app.domain.dtos import (
    AssetDTO,
    CloudChecksum,
    DownloadInstruction,
    DownloadOutcome,
    LibraryScopeDTO,
    ResourceDTO,
    ScanPageDTO,
)
from backend.app.domain.enums import MediaType, ResourceRole

DEFAULT_PAGE_SIZE = 200

__all__ = [
    "DEFAULT_PAGE_SIZE",
    "FakeAdapter",
    "FakeAssetSpec",
    "FakeFaults",
    "fake_content",
    "fake_sha256",
]


def fake_content(key: str, version: str, size: int) -> bytes:
    """确定性伪内容：同 key+version 恒等，跨内容不同（含同名同大小不同内容场景）。"""
    return b"".join(fake_content_chunks(key, version, size))


def fake_content_chunks(key: str, version: str, size: int, chunk_size: int = 1 << 20):
    """流式生成确定性伪内容 —— 供 T12 验证大文件不整体驻留内存。"""
    seed = hashlib.sha256(f"{key}|{version}".encode()).digest()
    written = 0
    counter = 0
    while written < size:
        take = min(chunk_size, size - written)
        block = hashlib.sha256(seed + counter.to_bytes(8, "big")).digest()
        # 块内重复填充到 take 长度（保持 fake_content 兼容：chunk_size=32 时等价旧算法）
        piece = (block * (take // len(block) + 1))[:take]
        yield piece
        written += take
        counter += 1


def fake_sha256(key: str, version: str, size: int) -> str:
    return hashlib.sha256(fake_content(key, version, size)).hexdigest()


@dataclass
class FakeResourceSpec:
    key: str
    version: str
    role: ResourceRole = ResourceRole.ORIGINAL_IMAGE
    size: int = 1024
    media_type: MediaType = MediaType.IMAGE
    filename: str | None = None
    checksum: CloudChecksum | None = None

    def to_dto(self, asset_date: datetime | None = None) -> ResourceDTO:
        return ResourceDTO(
            external_resource_key=self.key,
            version_key=self.version,
            version_inferred=False,
            role=self.role,
            original_filename=self.filename or f"{self.key}.{self._ext()}",
            expected_size=self.size,
            checksum=self.checksum,
            media_type=self.media_type,
            # 拍摄时间（目录结构 year_month 测试用）；缺失 → metadata 无 asset_date
            metadata={"asset_date": asset_date.isoformat()} if asset_date else {},
        )

    def _ext(self) -> str:
        if self.role == ResourceRole.ORIGINAL_VIDEO:
            return "mov"
        if self.role == ResourceRole.LIVE_MOTION:
            return "mov"
        return "jpg"


@dataclass
class FakeAssetSpec:
    asset_id: str
    media_type: MediaType = MediaType.IMAGE
    resources: list[FakeResourceSpec] = field(default_factory=list)
    # 备份范围测试：资产所属相簿路径（个人图库内）
    albums: list[str] = field(default_factory=list)
    # 拍摄时间（目录结构 year_month 测试用）；None = 云端未提供（诚实缺失）
    created_at: datetime | None = None


@dataclass
class FakeFaults:
    """故障注入开关 —— 对应 spec §15 测试矩阵。"""

    # 枚举故障：page_no -> 故障类型
    page_error_on: dict[int, str] = field(default_factory=dict)  # raise / empty_unexpected
    duplicate_ids_on_pages: set[int] = field(default_factory=set)
    shared_master_asset_ids: set[str] = field(default_factory=set)
    # 认证故障
    require_mfa: bool = False
    auth_expired_on_download: bool = False
    # 下载故障：按调用序号触发
    fail_download_calls: dict[int, str] = field(default_factory=dict)  # transfer_error/html/429/truncate/url_expired
    rate_limit_retry_after: int | None = 30


class FakeAdapter:
    def __init__(
        self,
        assets: list[FakeAssetSpec],
        faults: FakeFaults | None = None,
        page_size: int = DEFAULT_PAGE_SIZE,
        library_id: str = "primary-library",
        streaming: bool = False,
        shared_libraries: dict[str, list[FakeAssetSpec]] | None = None,
    ) -> None:
        self.assets = assets
        self.faults = faults or FakeFaults()
        self.page_size = page_size
        self.library_id = library_id
        self._auth = "NOT_CONFIGURED"
        self._download_call = itertools.count(1)
        self.streaming = streaming
        # 备份范围：共享图库（name → 资产）
        self.shared_libraries = shared_libraries or {}
        # 供测试断言的观测记录
        self.observed_mfa_codes: list[str] = []
        self.observed_cursors: list[str | None] = []
        self.observed_download_chunks: list[int] = []
        self.observed_routes: list[str] = []

    # ---------- 认证 ----------

    def auth_state(self) -> str:
        return self._auth

    def store_password(self, password: str) -> None:
        """与真实适配器签名对齐（API 层接受密码字段）；fake 不持久化任何凭据。"""
        self._stored_password = "set"  # 仅标记，不保留明文

    def begin_login(self, username: str, domain: str = "com") -> str:
        _ = username, domain  # fake 不区分区域；domain 仅为签名兼容（com/cn）
        if self.faults.require_mfa:
            self._auth = "PENDING_MFA"
            return "mfa_required"
        self._auth = "AUTHENTICATED"
        return "authenticated"

    def submit_mfa(self, code: str) -> str:
        self.observed_mfa_codes.append(code)
        self._auth = "AUTHENTICATED"
        return "authenticated"

    def ensure_authenticated(self) -> None:
        if self._auth != "AUTHENTICATED":
            raise AuthRequiredError("AUTH_REQUIRED", "fake adapter not authenticated")

    # ---------- 枚举 ----------

    def list_library_scopes(self) -> list[LibraryScopeDTO]:
        return [
            LibraryScopeDTO(
                external_library_id=self.library_id,
                scope="personal",
                supported=True,
                support_status="supported",
            ),
            LibraryScopeDTO(
                external_library_id="shared-albums",
                scope="shared_album",
                supported=False,
                support_status="unsupported",
            ),
        ]

    def list_scope_options(self) -> list[dict]:
        """备份范围菜单（真实枚举；无网络副作用）。"""
        options: list[dict] = [
            {
                "route": "library",
                "label": "个人图库（全部照片）",
                "scope": "personal",
                "supported": True,
                "count": len(self.assets),
            }
        ]
        album_paths = sorted({a for spec in self.assets for a in spec.albums})
        for path in album_paths:
            count = sum(1 for spec in self.assets if path in spec.albums)
            options.append(
                {
                    "route": f"album:{path}",
                    "label": path,
                    "scope": "personal",
                    "supported": True,
                    "count": count,
                }
            )
        for name, specs in self.shared_libraries.items():
            options.append(
                {
                    "route": f"shared-lib:{name}",
                    "label": f"共享图库 {name}",
                    "scope": "shared_library",
                    "supported": True,
                    "count": len(specs),
                }
            )
        return options

    def _resolve_route(self, library_id: str) -> list[FakeAssetSpec]:
        """路由 → 资产子集。library=全部；album:<path>=相簿；shared-lib:<name>=共享图库。"""
        self.observed_routes.append(library_id)
        if library_id.startswith("album:"):
            path = library_id.split(":", 1)[1]
            return [spec for spec in self.assets if path in spec.albums]
        if library_id.startswith("shared-lib:"):
            name = library_id.split(":", 1)[1]
            return list(self.shared_libraries.get(name, []))
        return list(self.assets)

    def fetch_page(self, library_id: str, cursor: str | None, page_size: int) -> ScanPageDTO:
        self.ensure_authenticated()
        page_no = int(cursor) if cursor else 0
        self.observed_cursors.append(cursor)
        route_assets = self._resolve_route(library_id)
        if page_no in self.faults.page_error_on:
            fault = self.faults.page_error_on[page_no]
            if fault == "raise":
                raise PaginationProtocolError("PAGINATION_INCOMPLETE", f"injected error on page {page_no}")
            if fault == "empty_unexpected":
                return ScanPageDTO(
                    page_no=page_no,
                    assets=(),
                    next_cursor=None,
                    terminal=False,
                    expected_total=len(route_assets),
                    duplicate_ids_in_page=0,
                )
            raise AdapterError("UNKNOWN", f"unknown fault {fault}")

        start = page_no * page_size
        page_assets = route_assets[start : start + page_size]
        is_last = start + page_size >= len(route_assets)
        duplicates = 0
        dtos = []
        for spec in page_assets:
            dtos.append(self._asset_dto(spec))
            if spec.asset_id in self.faults.shared_master_asset_ids:
                dtos.append(self._asset_dto(spec))  # 同一 Master 的第二条 Asset 记录
                duplicates += 1
        if page_no in self.faults.duplicate_ids_on_pages and dtos:
            dtos.append(dtos[0])
            duplicates += 1
        return ScanPageDTO(
            page_no=page_no,
            assets=tuple(dtos),
            next_cursor=None if is_last else str(page_no + 1),
            terminal=is_last,
            expected_total=len(route_assets),
            duplicate_ids_in_page=duplicates,
        )

    def _asset_dto(self, spec: FakeAssetSpec) -> AssetDTO:
        return AssetDTO(
            external_asset_id=spec.asset_id,
            media_type=spec.media_type,
            resources=tuple(r.to_dto(spec.created_at) for r in spec.resources),
        )

    # ---------- 下载 ----------

    def build_download(self, resource_key: str, version_key: str) -> DownloadInstruction:
        self.ensure_authenticated()
        spec = self._find_resource(resource_key, version_key)
        return DownloadInstruction(
            resource=spec.to_dto(),
            download_url=f"https://fake.invalid/download/{resource_key}/{version_key}",
            range_resume_supported=False,
        )

    def stream_download(
        self,
        instruction: DownloadInstruction,
        write_chunk: Callable[[bytes], None],
    ) -> DownloadOutcome:
        call_no = next(self._download_call)
        fault = self.faults.fail_download_calls.get(call_no)

        if fault == "429":
            raise RateLimitedError(self.faults.rate_limit_retry_after)
        if fault == "url_expired":
            raise DownloadURLExpiredError("URL_EXPIRED", "injected expiry")
        if fault == "auth_expired" or (self.faults.auth_expired_on_download and call_no == 1):
            self._auth = "EXPIRED"
            raise AuthRequiredError("AUTH_EXPIRED", "injected auth expiry")

        spec = self._find_resource(
            instruction.resource.external_resource_key, instruction.resource.version_key
        )

        if self.streaming:
            # T12 路径：分块生成，不整体驻留内存
            total = 0
            for chunk in fake_content_chunks(spec.key, spec.version, spec.size, chunk_size=1 << 20):
                write_chunk(chunk)
                self.observed_download_chunks.append(len(chunk))
                total += len(chunk)
            return DownloadOutcome(
                bytes_written=total,
                http_status=200,
                content_type="application/octet-stream",
                complete_transfer=True,
            )

        content = fake_content(spec.key, spec.version, spec.size)

        if fault == "html":
            body = b"<html><body>error</body></html>"
            write_chunk(body)
            return DownloadOutcome(
                bytes_written=len(body),
                http_status=200,
                content_type="text/html",
                complete_transfer=False,
                error_code="NON_MEDIA_RESPONSE",
            )
        if fault == "transfer_error":
            write_chunk(content[: len(content) // 2])
            raise AdapterError("TRANSFER_FAILED", "injected mid-stream failure")
        if fault == "truncate":
            truncated = content[: max(1, len(content) - 10)]
            write_chunk(truncated)
            return DownloadOutcome(
                bytes_written=len(truncated),
                http_status=200,
                content_type="application/octet-stream",
                complete_transfer=True,  # 伪装完整：交给 Verifier 用大小抓出
            )

        write_chunk(content)
        return DownloadOutcome(
            bytes_written=len(content),
            http_status=200,
            content_type="application/octet-stream",
            complete_transfer=True,
        )

    def _find_resource(self, key: str, version: str) -> FakeResourceSpec:
        for asset in self.assets:
            for resource in asset.resources:
                if resource.key == key and resource.version == version:
                    return resource
        # 共享图库资产同样可下载（此前只搜个人图库，共享资产下载必然失败）
        for specs in self.shared_libraries.values():
            for asset in specs:
                for resource in asset.resources:
                    if resource.key == key and resource.version == version:
                        return resource
        raise AdapterError("UNKNOWN", f"unknown resource {key}/{version}")
