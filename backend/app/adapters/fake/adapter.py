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
from typing import Any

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
    # 上游期望组件（fake/real 对齐）；None = 从 resources 角色派生
    expected_resource_roles: tuple[str, ...] | None = None
    # 上游未确认的关联关系（fake/real 对齐：real 参考解析对 master 缺失产标记）
    uncategorized_components: tuple[str, ...] = ()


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
    # fake/real 对齐（vendor-gateway-hardening）：认证状态机细分
    login_stays_connecting: bool = False  # begin_login 后停在 CONNECTING（resolve_login 推进）
    login_error_code: str | None = None  # 注入登录失败（INVALID_CREDENTIALS 等）
    mfa_via_sms: bool = False  # PENDING_MFA 细分：有可信号码（WebUI 引导走 SMS）
    use_2sa: bool = False  # 旧版两步验证路径（优先于 require_mfa 语义）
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
        trusted_phone_numbers: list[dict[str, Any]] | None = None,
        trusted_devices: list[dict[str, Any]] | None = None,
        mfa_code: str = "123456",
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
        # fake/real 对齐：SMS 2FA / 2SA 路径（确定性验证码，默认 "123456"）
        self.trusted_phone_numbers = trusted_phone_numbers or [
            {"id": 1, "obfuscated_number": "(•••) •••-1234"}
        ]
        self.trusted_devices = trusted_devices or [{"deviceId": "fake-device-1"}]
        self.mfa_code = mfa_code
        self._auth_method: str | None = None
        self._login_error: str | None = None
        self._login_error_code: str | None = None
        # 供测试断言的观测记录
        self.observed_mfa_codes: list[str] = []
        self.observed_cursors: list[str | None] = []
        self.observed_download_chunks: list[int] = []
        self.observed_routes: list[str] = []
        self.observed_sms_code_requests: list[int] = []
        self.observed_2sa_code_requests: list[dict[str, Any]] = []

    # ---------- 认证 ----------

    def auth_state(self) -> str:
        return self._auth

    def start(self) -> None:
        """与真实适配器签名对齐：fake 无后台生命周期，幂等空操作。"""
        self._auth_started = True

    def store_password(self, password: str) -> None:
        """与真实适配器签名对齐（API 层接受密码字段）；fake 不持久化任何凭据。"""
        self._stored_password = "set"  # 仅标记，不保留明文

    def _login_outcome(self) -> str:
        """require_mfa/use_2sa 的即时收敛结果（fake 同步建模真实后台线程）。"""
        if self.faults.use_2sa:
            self._auth = "PENDING_MFA"
            self._auth_method = "2sa"
            return "2sa_required"
        if self.faults.require_mfa:
            self._auth = "PENDING_MFA"
            self._auth_method = "2fa"
            if self.faults.mfa_via_sms and self.trusted_phone_numbers:
                return "mfa_sms_available"
            return "mfa_required"
        self._auth = "AUTHENTICATED"
        return "authenticated"

    def begin_login(self, username: str, domain: str = "com") -> str:
        _ = username, domain  # fake 不区分区域；domain 仅为签名兼容（com/cn）
        self._login_error = None
        self._login_error_code = None
        if self.faults.login_error_code:
            # 真实适配器：begin_login 立即返回 connecting，失败由后台线程落 ERROR
            self._auth = "ERROR"
            self._login_error_code = self.faults.login_error_code
            self._login_error = f"injected login failure ({self.faults.login_error_code})"
            return "connecting"
        if self.faults.login_stays_connecting:
            self._auth = "CONNECTING"
            return "connecting"
        return self._login_outcome()

    def resolve_login(self) -> str:
        """CONNECTING 态的确定性推进（对应真实适配器后台认证线程完成）。"""
        if self._auth == "CONNECTING":
            return self._login_outcome()
        return self.auth_next()

    def auth_next(self) -> str:
        """WebUI 引导信号（与真实适配器 auth_next 映射一致）。"""
        if self._auth == "CONNECTING":
            return "connecting"
        if self._auth == "PENDING_MFA":
            if self._auth_method == "2sa":
                return "2sa_required"
            if self._auth_method == "2fa" and self.trusted_phone_numbers and self.faults.mfa_via_sms:
                return "mfa_sms_available"
            return "mfa_required"
        if self._auth == "AUTHENTICATED":
            return "authenticated"
        if self._auth == "ERROR":
            return "login_failed"
        return "not_configured"

    def login_error(self) -> str | None:
        return self._login_error

    def login_error_code(self) -> str | None:
        return self._login_error_code

    def submit_mfa(self, code: str) -> str:
        self.observed_mfa_codes.append(code)
        self._auth = "AUTHENTICATED"
        return "authenticated"

    def _require_session(self, label: str) -> None:
        """SMS/2SA 方法与会话对齐（真实实现要求已发起登录）。"""
        if self._auth in ("NOT_CONFIGURED", "ERROR", "EXPIRED", "CONNECTING"):
            raise AuthRequiredError("AUTH_REQUIRED", f"fake adapter has no session for {label}")

    # ---------- SMS 2FA / 2SA（fake/real 对齐，确定性验证码） ----------

    def list_trusted_phone_numbers(self) -> list[dict[str, Any]]:
        self._require_session("trusted phone numbers")
        return [dict(n) for n in self.trusted_phone_numbers]

    def send_sms_code(self, device_id: int) -> bool:
        self._require_session("sms code")
        self.observed_sms_code_requests.append(device_id)
        return True

    def submit_sms_code(self, device_id: int, code: str) -> str:
        self._require_session("sms code validation")
        _ = device_id
        if code != self.mfa_code:
            raise AuthRequiredError("AUTH_EXPIRED", "sms 2fa code rejected by fake")
        self._auth = "AUTHENTICATED"
        return "AUTHENTICATED"

    def list_2sa_devices(self) -> list[dict[str, Any]]:
        self._require_session("2sa devices")
        return [dict(d) for d in self.trusted_devices]

    def send_2sa_code(self, device: dict[str, Any]) -> bool:
        self._require_session("2sa code")
        self.observed_2sa_code_requests.append(dict(device))
        return True

    def submit_2sa(self, device: dict[str, Any], code: str) -> str:
        self._require_session("2sa code validation")
        _ = device
        if code != self.mfa_code:
            raise AuthRequiredError("AUTH_EXPIRED", "2sa code rejected by fake")
        self._auth = "AUTHENTICATED"
        return "AUTHENTICATED"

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
        """offset 语义（与 real / ADR-0001 对齐）：cursor = 已取条数。

        page_no 仍为 offset // page_size（故障注入键与 ScanPageDTO.page_no）。
        """
        self.ensure_authenticated()
        try:
            offset = int(cursor) if cursor else 0
        except ValueError as exc:
            raise PaginationProtocolError("PAGINATION_INCOMPLETE", f"bad cursor {cursor!r}") from exc
        page_no = offset // page_size if page_size else 0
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

        start = offset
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
            next_cursor=None if is_last else str(start + page_size),
            terminal=is_last,
            expected_total=len(route_assets),
            duplicate_ids_in_page=duplicates,
        )

    def _asset_dto(self, spec: FakeAssetSpec) -> AssetDTO:
        expected = spec.expected_resource_roles
        if expected is None:
            # 缺省从资源角色派生（真实适配器由上游 master 记录判定）
            expected = tuple(dict.fromkeys(r.role.value for r in spec.resources))
        return AssetDTO(
            external_asset_id=spec.asset_id,
            media_type=spec.media_type,
            resources=tuple(r.to_dto(spec.created_at) for r in spec.resources),
            expected_resource_roles=expected,
            uncategorized_components=spec.uncategorized_components,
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

    def refresh_download_url(self, resource_key: str, version_key: str) -> str | None:
        """与真实适配器签名对齐；fake 的 URL 恒不过期 → 诚实返回 None（无刷新能力）。"""
        _ = resource_key, version_key
        return None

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
