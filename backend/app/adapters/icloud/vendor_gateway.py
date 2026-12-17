"""Vendor 网关 —— vendored pyicloud_ipd 内部对象与字段的唯一访问点。

架构还债 5.3（vendor 边界收口）：real.py 曾在多处直接触碰 vendor 私有结构
（``PhotoAsset._asset_record``、``PhotoAsset(master, asset)`` 位置构造、
``PyiCloudService`` 第 4 个位置参数 ``None``、photos 库对象的
``service_endpoint/params/zone_id/session``），并以 getattr 默认值兜底——
vendor 升级结构漂移后会**静默产出空数据**（零资源纳管 → 分母为 0 的假
"已验证备份"，历史上真实发生过，见 real.py versions 注释）。本模块把全部
字段级 vendor 依赖收口到一处，并对每项依赖做访问期存在性断言：结构不符
抛 :class:`VendorCompatibilityError` —— 宁可报错，绝不静默。

对 real.py 暴露两类接口：
- vendor 对象构造：:func:`build_service` / :func:`new_photo_asset`
  （inspect 签名断言后关键字构造，vendor 改签名即显式报错）
- 归一化读取：:func:`asset_record_of` / :func:`master_record_of` /
  :func:`backup_versions` / :func:`lookup_master_versions` /
  :func:`expected_roles` —— vendor 内部对象不越过本模块向上渗透
"""

from __future__ import annotations

import inspect
import json
import logging
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from backend.app.adapters.base import AdapterError
from backend.app.domain.enums import ResourceRole

logger = logging.getLogger(__name__)


class VendorCompatibilityError(AdapterError):
    """vendored pyicloud_ipd 结构与本模块假设不符（版本漂移）。

    语义：这不是上游数据问题、也不是网络问题，而是 vendored 代码换版后
    本网关赖以工作的内部结构消失了 —— 必须显式失败并指认缺失点，
    绝不允许经 getattr 默认值静默产出空数据。
    """

    def __init__(self, message: str) -> None:
        super().__init__("VENDOR_INCOMPATIBLE", message)


def ensure_vendor_on_path() -> None:
    """将 backend/vendor 加入 sys.path。

    pyicloud_ipd 以 vendored 源码随仓库分发（backend/vendor/pyicloud_ipd，
    见 PROVENANCE.md），不是 pip 依赖；Docker 镜像与源码运行均需此路径。
    （原 real.py 实现，迁移至此统一收口；real.py 保留同名再导出。）
    """
    vendor_dir = Path(__file__).resolve().parents[3] / "vendor"
    if vendor_dir.is_dir() and str(vendor_dir) not in sys.path:
        sys.path.insert(0, str(vendor_dir))


_MISSING = object()


def _require_attr(obj: Any, name: str, context: str) -> Any:
    """存在性断言读取：属性缺失 = 结构漂移，显式报错（绝不 getattr 静默默认值）。"""
    value = getattr(obj, name, _MISSING)
    if value is _MISSING:
        raise VendorCompatibilityError(
            f"{context}: vendor object missing attribute {name!r} "
            "(vendored pyicloud_ipd structure drifted; update vendor_gateway)"
        )
    return value


# ---------- 角色-版本映射：单一事实来源 ----------


@dataclass(frozen=True)
class VersionSpec:
    """一个 CPL 版本（角色键 ↔ master 字段前缀 ↔ 备份角色）的唯一定义。"""

    role_key: str  # 解析层角色键（"original" 等，parse_cpl_page 使用）
    field_prefix: str  # CPLMaster/CPLAsset 字段前缀（上游 PHOTO_VERSION_LOOKUP）
    downloadable: bool  # 是否纳入备份集合（spec §5 默认策略：medium/thumb 不纳）
    image_role: ResourceRole
    video_role: ResourceRole


VERSION_SPECS: tuple[VersionSpec, ...] = (
    VersionSpec("original", "resOriginal", True, ResourceRole.ORIGINAL_IMAGE, ResourceRole.ORIGINAL_VIDEO),
    VersionSpec("original_alt", "resOriginalAlt", True, ResourceRole.EDITED_IMAGE, ResourceRole.EDITED_VIDEO),
    VersionSpec(
        "live_motion_original", "resOriginalVidCompl", True, ResourceRole.LIVE_MOTION, ResourceRole.LIVE_MOTION
    ),
    # 预览级版本：photo_size 显式启用后按各自预览角色纳管（optional）；
    # 视频无此版本（video_role UNKNOWN → role_for_size 恒 None）
    VersionSpec("medium", "resJPEGMed", False, ResourceRole.MEDIUM_IMAGE, ResourceRole.UNKNOWN),
    VersionSpec("thumb", "resJPEGThumb", False, ResourceRole.THUMB_IMAGE, ResourceRole.UNKNOWN),
    # adjusted（resJPEGFull，编辑后 JPEG）：photo_size 设置显式启用后按
    # edited 系角色纳管（optional，不进「已验证备份」必需集）。
    # video_role=UNKNOWN 是防御：上游为视频只发 ORIGINAL/MEDIUM/THUMB
    # （vendor photos.py 的 VIDEO_VERSION_LOOKUP 无 ADJUSTED 条目），adjusted
    # 内容是 JPEG 预览字节——若 vendor 结构漂移真的为视频发出该条目，UNKNOWN
    # → role_for_size 返回 None 跳过，绝不把 JPEG 注册成 -adjusted 视频文件。
    VersionSpec("adjusted", "resJPEGFull", False, ResourceRole.EDITED_IMAGE, ResourceRole.UNKNOWN),
)


def master_field_version_table() -> dict[str, str]:
    """解析层映射：role_key → CPLMaster 字段前缀（real.VERSION_FIELDS 的来源）。"""
    return {spec.role_key: spec.field_prefix for spec in VERSION_SPECS}


DOWNLOADABLE_ROLE_KEYS: frozenset[str] = frozenset(
    spec.role_key for spec in VERSION_SPECS if spec.downloadable
)

_size_role_map: dict[Any, VersionSpec] | None = None


def _version_spec_for_size(size_key: Any) -> VersionSpec | None:
    """vendor 枚举 size_key → VersionSpec（惰性建映射，需 vendor 可导入）。"""
    global _size_role_map
    if _size_role_map is None:
        ensure_vendor_on_path()
        from pyicloud_ipd.version_size import AssetVersionSize, LivePhotoVersionSize

        _size_role_map = {
            AssetVersionSize.ORIGINAL: VERSION_SPECS[0],
            AssetVersionSize.ALTERNATIVE: VERSION_SPECS[1],
            LivePhotoVersionSize.ORIGINAL: VERSION_SPECS[2],
            AssetVersionSize.MEDIUM: VERSION_SPECS[3],
            AssetVersionSize.THUMB: VERSION_SPECS[4],
            AssetVersionSize.ADJUSTED: VERSION_SPECS[5],
        }
    return _size_role_map.get(size_key)


def role_for_size(
    size_key: Any, is_video: bool, config_sizes: frozenset[str] | None = None
) -> ResourceRole | None:
    """vendor 枚举 size_key → 备份角色；未启用版本 → None。

    扫描转换（_convert_photo_asset）与下载 URL 刷新（lookup_master_versions）
    共用的唯一映射 —— 两路径角色口径由构造保证一致。

    - config_sizes=None：无 photo_size 配置（如旧 stub），按 spec.downloadable
      静态基线（original/original_alt/live_motion）—— 历史行为；
    - config_sizes=frozenset：photo_size 展开后的角色键集合，**权威开关**
      （集合成员资格决定纳管与否，含基线版本也需在集合内）；
    - 角色解析结果为 UNKNOWN（如视频的 medium/thumb）→ None（unknown 绝不
      静默纳管）。
    """
    spec = _version_spec_for_size(size_key)
    if spec is None:
        return None
    if config_sizes is None:
        if not spec.downloadable:
            return None
    elif spec.role_key not in config_sizes:
        return None
    role = spec.video_role if is_video else spec.image_role
    return None if role is ResourceRole.UNKNOWN else role


# ---------- vendor 对象构造（签名断言 + 关键字构造） ----------


def _require_signature_params(func: Any, names: tuple[str, ...], context: str) -> None:
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError) as exc:
        raise VendorCompatibilityError(f"{context}: unable to introspect signature: {exc}") from exc
    missing = [n for n in names if n not in params]
    if missing:
        raise VendorCompatibilityError(
            f"{context}: vendor signature missing parameters {missing} "
            "(vendored pyicloud_ipd structure drifted; update vendor_gateway)"
        )


def build_service(
    username: str, password_provider: Any, cookie_directory: str, domain: str
) -> Any:
    """构造 PyiCloudService。

    历史实现以第 4 个位置参数传 ``None``（response_observer）—— vendor 改
    参数顺序即静默错位。这里先断言签名含全部依赖参数，再关键字构造。
    """
    ensure_vendor_on_path()
    from pyicloud_ipd.base import PyiCloudService

    _require_signature_params(
        PyiCloudService.__init__,
        ("domain", "apple_id", "password_provider", "response_observer", "cookie_directory"),
        "PyiCloudService.__init__",
    )
    return PyiCloudService(
        domain,
        username,
        password_provider,
        response_observer=None,
        cookie_directory=cookie_directory,
    )


def new_photo_asset(master_record: dict[str, Any], asset_record: dict[str, Any]) -> Any:
    """构造 vendor PhotoAsset（关键字对齐 vendor 签名；结构漂移显式报错）。"""
    ensure_vendor_on_path()
    from pyicloud_ipd.services.photos import PhotoAsset

    _require_signature_params(
        PhotoAsset.__init__, ("master_record", "asset_record"), "PhotoAsset.__init__"
    )
    return PhotoAsset(master_record=master_record, asset_record=asset_record)


# ---------- 归一化读取 ----------


def asset_record_of(photo_asset: Any) -> dict[str, Any]:
    """CPLAsset 记录（asset 身份、assetDate 等）。私有属性缺失显式报错。"""
    record = _require_attr(photo_asset, "_asset_record", "PhotoAsset")
    return record or {}


def master_record_of(photo_asset: Any) -> dict[str, Any]:
    """CPLMaster 记录（版本字段、expected roles 探测）。私有属性缺失显式报错。"""
    record = _require_attr(photo_asset, "_master_record", "PhotoAsset")
    return record or {}


@dataclass(frozen=True)
class VendorVersion:
    """vendor 版本对象的归一化投影（vendor 对象本身不越过网关向上渗透）。"""

    size_key: str  # 枚举 value 字符串（"original" 等，resource_key 组成部分）
    role: ResourceRole
    url: str
    size: int | None  # 字节数（亦作推断 version_key，审计 §3 无稳定版本 ID）
    checksum_b64: str | None  # 上游 fileChecksum（base64，语义未验证）
    download_prefix: str  # str(size_key)（metadata.download_prefix 透传）


def backup_versions(
    photo_asset: Any, *, is_video: bool, config_sizes: frozenset[str] | None = None
) -> list[VendorVersion]:
    """PhotoAsset.versions → 归一化备份版本列表。

    - ``versions`` 是 @property（误加调用括号会 TypeError，历史上让全量资产
      版本解析失败、零资源纳管）—— 这里断言其存在且为 dict，契约漂移显式报错；
    - 仅保留 photo_size 配置纳管的版本（config_sizes=None → 静态基线），
      其余（role_for_size → None）与无 URL 的条目跳过，口径与下载刷新一致。
    """
    versions = _require_attr(photo_asset, "versions", "PhotoAsset")
    if not isinstance(versions, dict):
        raise VendorCompatibilityError(
            "PhotoAsset.versions did not return a dict "
            "(property contract drifted; update vendor_gateway)"
        )
    out: list[VendorVersion] = []
    for size_key, version in versions.items():
        role = role_for_size(size_key, is_video, config_sizes)
        if role is None:
            continue
        url = getattr(version, "url", None)
        if not url:
            continue
        out.append(
            VendorVersion(
                size_key=str(getattr(size_key, "value", size_key)),
                role=role,
                url=url,
                size=getattr(version, "size", None),
                checksum_b64=getattr(version, "checksum", None),
                download_prefix=str(size_key),
            )
        )
    return out


def has_companion_video(master_fields: dict[str, Any]) -> bool:
    """master 字段是否含 Live Photo 伴随视频（resOriginalVidCompl 前缀探测）。"""
    return any(key.startswith("resOriginalVidCompl") for key in master_fields)


def expected_roles(
    master_record: dict[str, Any] | None, is_video: bool, include_live: bool = True
) -> tuple[str, ...]:
    """上游期望组件（T04）—— 记录级解析与 vendor 对象路径共用的唯一实现。

    - 视频 → original_video
    - Live Photo（含伴随视频）→ 照片 + live_motion（include_live=False 时
      只期望照片 —— photo_size 关闭 live_photo 时期望随之收窄，完成度判定
      不再因「未纳管组件」扣减）
    - master 记录缺失（None）→ 空元组（调用方以 uncategorized_components 标记）
    """
    if master_record is None:
        return ()
    if is_video:
        return ("original_video",)
    if has_companion_video(master_record.get("fields", {})):
        return ("original_image", "live_motion") if include_live else ("original_image",)
    return ("original_image",)


def lookup_master_versions(
    photos_service: Any, master_name: str, config_sizes: frozenset[str] | None = None
) -> list[VendorVersion]:
    """按 master recordName 逐 zone 单查 CPLMaster，返回解析出的备份版本。

    vendor 没有单资产 API，这里收口 real.py 的 records/lookup 本地补丁：
    - zone 候选 = photos 服务本体 + 全部 private/shared 库（按 zone_id 去重）；
    - 每个候选的 ``service_endpoint/params/zone_id/session`` 做**存在性断言**
      （缺失 = 结构漂移 → VendorCompatibilityError，不再静默跳过该 zone）；
    - 单 zone 的网络/解析失败保持既有 continue 语义（数据/网络问题 ≠ 结构漂移）；
    - master 记录经 :func:`new_photo_asset` 构造（asset_record 留空 fields，
      versions 走 master 兜底），版本解析与扫描共用 :func:`backup_versions`。
    全部 zone 无结果 → []。
    """
    ensure_vendor_on_path()
    from pyicloud_ipd.services.photos import AssetItemType

    candidates: list[Any] = [photos_service]
    private = getattr(photos_service, "private_libraries", None) or {}
    shared = getattr(photos_service, "shared_libraries", None) or {}
    candidates.extend(private.values())
    candidates.extend(shared.values())

    out: list[VendorVersion] = []
    seen_zones: set[str] = set()
    for lib in candidates:
        endpoint = _require_attr(lib, "service_endpoint", "photos library")
        params = _require_attr(lib, "params", "photos library")
        zone_id = _require_attr(lib, "zone_id", "photos library")
        session = _require_attr(lib, "session", "photos library")
        if not (endpoint and params and zone_id and session):
            continue  # 空壳候选（属性在但为空）—— 非结构漂移
        zone_key = json.dumps(zone_id, sort_keys=True, default=str)
        if zone_key in seen_zones:
            continue
        seen_zones.add(zone_key)
        try:
            url = f"{endpoint}/records/lookup?{urlencode(params)}"
            body = {
                "records": [{"recordName": master_name, "recordType": "CPLMaster"}],
                "zoneID": zone_id,
            }
            resp = session.post(url, data=json.dumps(body), headers={"Content-type": "text/plain"})
            records = resp.json().get("records", [])
            if not records:
                continue
            pa = new_photo_asset(records[0], {"fields": {}})
            is_video = pa.item_type == AssetItemType.MOVIE
            out.extend(backup_versions(pa, is_video=is_video, config_sizes=config_sizes))
        except VendorCompatibilityError:
            raise
        except Exception:  # noqa: BLE001 —— 单 zone 网络级失败换下一个；全部失败返回 []
            logger.debug("download url refresh lookup failed in one zone", exc_info=True)
            continue
    return out
