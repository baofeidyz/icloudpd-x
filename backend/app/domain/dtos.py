"""Adapter ↔ 领域层 DTO 契约（spec §4：类型明确、区分未知与空值）。

规则：
- 字段缺失 = None（未知）；空字符串/0 不是未知。
- 临时下载 URL 不是资源身份，只能出现在 download 请求路径上，禁止持久化。
- checksum 一律附 verified_semantics 标记：算法/编码/字节语义未经审计验证前为 False。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .enums import MediaType, ResourceRole


@dataclass(frozen=True, slots=True)
class CloudChecksum:
    """云端提供的校验值。verified_semantics=False 时禁止用于强验证（spec §9）。"""

    algorithm: str
    value: str
    verified_semantics: bool


@dataclass(frozen=True, slots=True)
class ResourceDTO:
    """一个可下载的媒体组件（版本 + 角色）。"""

    external_resource_key: str
    version_key: str
    version_inferred: bool
    role: ResourceRole
    original_filename: str | None
    expected_size: int | None  # bytes；None = 云端未提供
    checksum: CloudChecksum | None
    media_type: MediaType
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AssetDTO:
    """逻辑 Asset：与 UI 照片一一对应的记录，可引用多个 Resource（Live Photo 等）。"""

    external_asset_id: str
    media_type: MediaType
    resources: tuple[ResourceDTO, ...]
    # 上游声明的期望组件角色（如 Live Photo 期望 image+live_motion）：
    # 枚举结果缺失期望组件时，Asset 不得标为完整（T04）
    expected_resource_roles: tuple[str, ...] = ()
    # 上游未确认的关联关系必须保留原始提示，不静默丢弃
    uncategorized_components: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LibraryScopeDTO:
    """图库范围及支持状态（spec：unsupported/unknown 必须暴露）。"""

    external_library_id: str
    scope: str  # personal / shared_album / shared_library / hidden / recently_deleted / unknown
    supported: bool
    support_status: str  # supported / unsupported / unknown


@dataclass(frozen=True, slots=True)
class ScanPageDTO:
    """一页枚举结果。cursor 语义由 Adapter 定义；终端信号由 terminal 标记表达。"""

    page_no: int
    assets: tuple[AssetDTO, ...]
    next_cursor: str | None  # None 且 terminal=True 才是正常终止
    terminal: bool
    expected_total: int | None  # 云端计数，可能缺失
    duplicate_ids_in_page: int  # 页内重复 ID 计数（正常/异常由协议验证区分）


@dataclass(frozen=True, slots=True)
class DownloadInstruction:
    """一次下载执行所需的全部信息。临时 URL 即用即取，不落日志。"""

    resource: ResourceDTO
    download_url: str
    # Range 续传仅在上游经验证支持时允许；验证失败必须整体重下
    range_resume_supported: bool


@dataclass(frozen=True, slots=True)
class DownloadOutcome:
    """Adapter 下载执行结果。Verifier 独立判定，Adapter 不得自行宣称成功。"""

    bytes_written: int
    http_status: int | None
    content_type: str | None
    complete_transfer: bool  # 可信完整传输证据（状态 200/206 + 长度一致）
    error_code: str | None = None
    error_message: str | None = None
