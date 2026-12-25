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

import hashlib
import inspect
import json
import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from backend.app.adapters.base import (
    AdapterError,
    AuthRequiredError,
    PaginationProtocolError,
    RateLimitedError,
)
from backend.app.adapters.icloud.login_errors import (
    KIND_AUTH_REQUIRED,
    classify_upstream_exception,
)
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
    if config_sizes and "adjusted" in config_sizes:
        fields = asset_record_of(photo_asset).get("fields") or {}
        if not is_video and any(v.size_key == "adjusted" for v in out):
            # A master-only JPEG may be a preview. Edited copies must belong to the asset.
            if not (((fields.get("resJPEGFullRes") or {}).get("value")) or {}).get("downloadURL"):
                out = [v for v in out if v.size_key != "adjusted"]
        value = (fields.get("resVidFullRes") or {}).get("value") or {}
        if is_video and value.get("downloadURL"):
            out.append(
                VendorVersion(
                    "adjusted",
                    ResourceRole.EDITED_VIDEO,
                    value["downloadURL"],
                    value.get("size"),
                    value.get("fileChecksum"),
                    "resVidFull",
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


def _require_cleanup(condition: bool) -> None:
    if not condition:
        raise AdapterError("CLEANUP_REJECTED", "cloud backup evidence unavailable or stale")


def primary_library(photos: Any) -> Any:
    """The personal library, chosen by name. Never the first zone in the list.

    zones/list has no stable order: on accounts with a shared library the
    SharedSync zone has been observed first, and taking the first entry would
    enumerate the shared library as if it were the personal one.
    """
    libraries = photos.private_libraries
    zone = str((getattr(photos, "zone_id", None) or {}).get("zoneName") or "")
    if zone and zone in libraries:
        return libraries[zone]
    personal = {n: lib for n, lib in libraries.items() if not str(n).startswith("SharedSync-")}
    named = {n: lib for n, lib in personal.items() if str(n).startswith("PrimarySync")}
    if len(named) == 1:
        return next(iter(named.values()))
    if len(personal) == 1:
        return next(iter(personal.values()))
    raise PaginationProtocolError(
        "PAGINATION_INCOMPLETE", "personal library zone is missing or ambiguous"
    )


def _cleanup_library(photos: Any, route: str) -> Any:
    """解析单个 zone，不允许全库搜索或将共享库请求落到主库。"""
    private = photos.private_libraries
    if route in ("library", "primary-library"):
        library = primary_library(photos)
        _require_cleanup(library is photos and library.zone_id["zoneName"].startswith("PrimarySync"))
    else:
        prefix, _, name = route.partition(":")
        _require_cleanup(prefix == "shared-lib" and bool(name))
        shared = photos.shared_libraries
        _require_cleanup(name in shared or name.startswith("SharedSync-"))
        candidates = [libs[name] for libs in (shared, private) if name in libs]
        _require_cleanup(len(candidates) == 1)
        library = candidates[0]
        _require_cleanup(library.zone_id["zoneName"] == name and not name.startswith("PrimarySync"))
    return library


def _cleanup_records(library: Any, operation: str, data: dict[str, Any]) -> list[dict]:
    endpoint = library.service_endpoint
    _require_cleanup(endpoint.startswith("https://"))
    response = library.session.post(
        f"{endpoint}/records/{operation}?{urlencode(library.params)}",
        data=json.dumps({**data, "zoneID": library.zone_id}),
        headers={"Content-Type": "application/json"},
        timeout=60,
        allow_redirects=False,
    )
    _require_cleanup(response.status_code == 200)
    body = response.json()
    _require_cleanup(not (body.get("hasError") or body.get("serverErrorCode") or body.get("error")))
    records = body["records"]
    for record in records:
        _require_cleanup(not (record.get("serverErrorCode") or record.get("deleted") or record.get("error")))
        if "zoneID" in record:
            _require_cleanup(record["zoneID"]["zoneName"] == library.zone_id["zoneName"])
    return records


def _record_pair(library: Any, asset_id: str, master_id: str) -> tuple[dict, dict]:
    requested = [
        {"recordName": asset_id, "recordType": "CPLAsset"},
        {"recordName": master_id, "recordType": "CPLMaster"},
    ]
    records = _cleanup_records(library, "lookup", {"records": requested})
    _require_cleanup(len(records) == 2)
    by_type = {r["recordType"]: r for r in records}
    for target in requested:
        record = by_type[target["recordType"]]
        _require_cleanup(record["recordName"] == target["recordName"])
        tag = record["recordChangeTag"]
        _require_cleanup(isinstance(tag, str) and bool(tag))
    fields = by_type["CPLAsset"]["fields"]
    _require_cleanup(fields["masterRef"]["value"]["recordName"] == master_id)
    return by_type["CPLAsset"], by_type["CPLMaster"]


def _cleanup_pair(library: Any, asset_id: str, master_id: str) -> tuple[dict, dict]:
    asset, master = _record_pair(library, asset_id, master_id)
    fields = asset["fields"]
    for flag in ("isDeleted", "isExpunged"):
        _require_cleanup(flag not in fields or fields[flag]["value"] == 0)
    return asset, master


def _verify_cleanup_bytes(
    library: Any, asset: dict, master: dict, resources: dict[str, tuple[int, str]]
) -> None:
    """不信任推断的 size 版本键或未知算法的 fileChecksum。逐个比对当前云端字节。"""
    ensure_vendor_on_path()
    from pyicloud_ipd.services.photos import AssetItemType

    photo = new_photo_asset(master, asset)
    _require_cleanup(photo.item_type in (AssetItemType.IMAGE, AssetItemType.MOVIE))
    versions = backup_versions(
        photo,
        is_video=photo.item_type == AssetItemType.MOVIE,
        config_sizes=frozenset(spec.role_key for spec in VERSION_SPECS),
    )
    remote = {resource_identity(photo.id, asset["recordName"], v): v for v in versions}
    if "resVidFullRes" in asset["fields"] and photo.item_type == AssetItemType.MOVIE:
        _require_cleanup(any(v.size_key == "adjusted" for v in versions))
    roles = {v.role for v in versions}
    _require_cleanup(bool(roles & {ResourceRole.ORIGINAL_IMAGE, ResourceRole.ORIGINAL_VIDEO}))
    # 即使扫描偏好关闭 Live Photo 或备选原片，也不能遗漏；字段残缺同样拒绝。
    for record in (master, asset):
        fields = record["fields"]
        if has_companion_video(fields):
            _require_cleanup(ResourceRole.LIVE_MOTION in roles)
        if any(key.startswith("resOriginalAlt") for key in fields):
            _require_cleanup(any(v.size_key == "alternative" for v in versions))
        if photo.item_type == AssetItemType.IMAGE and "resJPEGFullRes" in fields:
            _require_cleanup(any(v.size_key == "adjusted" for v in versions))
    # Only medium and thumbnail previews may be absent from the configured backup.
    required = {k for k, v in remote.items() if v.size_key not in ("medium", "thumb")}
    _require_cleanup(required <= resources.keys() <= remote.keys())
    for key, (size, digest) in resources.items():
        version = remote[key]
        _require_cleanup(size > 0 and version.size == size and version.url.startswith("https://"))
        sha = hashlib.sha256()
        count = 0
        with library.session.get(version.url, stream=True, timeout=60) as response:
            _require_cleanup(response.status_code == 200)
            for chunk in response.iter_content(chunk_size=1 << 20):
                count += len(chunk)
                _require_cleanup(count <= size)
                sha.update(chunk)
        _require_cleanup(count == size and sha.hexdigest() == digest)


def move_to_recently_deleted(
    service: Any,
    route: str,
    asset_id: str,
    resources: dict[str, tuple[int, str]],
    *,
    account_key: str,
    before_write: Callable[[], None],
) -> None:
    """同 upstream delete_photo：只更新指定 CPLAsset.isDeleted，绝不重试或永久删除。"""
    try:
        key = hashlib.sha256(f"{service.apple_id.lower()}:{service.domain}".encode()).hexdigest()[:16]
        _require_cleanup(key == account_key and bool(asset_id))
        library = _cleanup_library(service.photos, route)
        _require_cleanup(library.session is service.session)
        (master_id,) = {k.rsplit(":", 2)[0] for k in resources if not k.endswith(":adjusted")}
        _require_cleanup(bool(master_id))
        asset, master = _cleanup_pair(library, asset_id, master_id)
        _verify_cleanup_bytes(library, asset, master, resources)
        # 大文件比对可持续数分钟。重新核对两个版本，再以原始资产 tag 条件写入。
        fresh = _cleanup_pair(library, asset_id, master_id)
        for old, new in zip((asset, master), fresh, strict=True):
            _require_cleanup(old["recordChangeTag"] == new["recordChangeTag"])
    except Exception:
        raise AdapterError("CLEANUP_REJECTED", "cloud backup verification failed") from None

    record = {
        "recordName": asset_id,
        "recordType": "CPLAsset",
        "recordChangeTag": asset["recordChangeTag"],
        "fields": {"isDeleted": {"value": 1}},
    }
    before_write()
    try:
        (result,) = _cleanup_records(library, "modify", {
            "atomic": True,
            "desiredKeys": ["isDeleted"],
            "operations": [{"operationType": "update", "record": record}],
        })
        _require_cleanup(result["recordName"] == asset_id and result["recordType"] == "CPLAsset")
        _require_cleanup(result["fields"]["isDeleted"]["value"] == 1)
    except Exception:
        raise AdapterError("CLEANUP_UNCERTAIN", "cloud removal not confirmed") from None


class RebuildRequired(Exception):
    """No safe delta projection can be constructed.

    The message names the shape of the response that forced a full scan. It is a
    fixed description plus at most a CloudKit record type: never an identifier.
    """

    # Kinds the interface can name without parsing the sentence.
    TOKEN, ZONE, RECORDS, VOLUME, MALFORMED = "token", "zone", "records", "volume", "malformed"

    def __init__(self, reason: str = "change stream could not be read", kind: str = RECORDS) -> None:
        super().__init__(reason)
        self.kind = kind


MAX_DELTA_PAGES = 100
# A day of uploads is a few thousand records. The bound keeps one replay in
# memory and in one transaction; beyond it a full enumeration is the cheaper way.
MAX_DELTA_RECORDS = 20000


# Vendor sessions raise on 421/450 and on error bodies before a caller can inspect
# them. Classify by code only: messages may carry account or request details.
_ZONE_REBUILD_CODES = frozenset({"CHANGE_TOKEN_EXPIRED", "SYNC_TOKEN_EXPIRED", "ZONE_NOT_FOUND"})
_ZONE_AUTH_CODES = frozenset(
    {"401", "403", "421", "450", "AUTHENTICATION_FAILED", "ACCESS_DENIED"}
)
# Apple's throttling code name is unverified; HTTP 429 is the documented signal.
_ZONE_LIMIT_CODES = frozenset({"429", "TOO_MANY_REQUESTS", "LIMIT_EXCEEDED"})


def _zone_status(response):
    return str(getattr(response, "status_code", "") or "")


def _zone_error(code, retry_after=None):
    if code in _ZONE_REBUILD_CODES:
        raise RebuildRequired("change token expired or zone missing", RebuildRequired.TOKEN) from None
    if code in _ZONE_AUTH_CODES:
        raise AuthRequiredError("AUTH_REQUIRED", "zone session rejected") from None
    if code in _ZONE_LIMIT_CODES:
        raise RateLimitedError(retry_after)
    raise AdapterError("ZONE_UNAVAILABLE", "zone read failed") from None


def _retry_after(response):
    headers = getattr(response, "headers", None) or {}
    value = headers.get("Retry-After")
    return int(value) if value and str(value).isdigit() else None


def _zone_read(library, path, payload):
    try:
        response = library.session.post(
            f"{library.service_endpoint}/{path}",
            data=json.dumps(payload),
            headers={"Content-Type": "text/plain"},
            timeout=60,
            allow_redirects=False,
        )
    except Exception as exc:  # noqa: BLE001 —— 归一为 AdapterError 子类，不透传上游文案
        code = str(getattr(exc, "code", "") or "")
        if classify_upstream_exception(exc) == KIND_AUTH_REQUIRED or code:
            # A recognised upstream failure: its text may name the account or request.
            try:
                _zone_error(code)
            except AdapterError as mapped:
                raise mapped from None
        raise AdapterError("ZONE_UNAVAILABLE", "zone read failed") from exc
    if _zone_status(response) != "200":
        _zone_error(_zone_status(response), _retry_after(response))
    return response.json()["zones"]


def zone_checkpoint(photos, route):
    library = _cleanup_library(photos, route)
    zones = _zone_read(library, "zones/list", {})
    matches = [
        x
        for x in zones
        if x.get("zoneID", {}).get("zoneName") == library.zone_id["zoneName"]
        and x.get("syncToken")
        and not x.get("deleted")
        and not x.get("serverErrorCode")
    ]
    if len(matches) != 1:
        raise RebuildRequired("zone missing or ambiguous in the zone list", RebuildRequired.ZONE)
    return {"endpoint": library.service_endpoint, "id": matches[0]["zoneID"]}, matches[0][
        "syncToken"
    ]


def read_changes(library, zone, token):
    """Keep only the last change for each record. An empty page can be non-terminal."""
    seen = {token}
    records = {}
    if library.service_endpoint != zone["endpoint"] or not token:
        raise RebuildRequired("zone moved to another endpoint or token missing", RebuildRequired.TOKEN)
    for page in range(1, MAX_DELTA_PAGES + 1):
        request = {"zoneID": zone["id"], "syncToken": token, "resultsLimit": 200}
        results = _zone_read(library, "changes/zone", {"zones": [request], "resultsLimit": 200})
        if len(results) != 1:
            raise RebuildRequired("change response did not describe the requested zone", RebuildRequired.MALFORMED)
        result = results[0]
        code = result.get("serverErrorCode") or result.get("error")
        if code:
            _zone_error(code)
        if (
            result.get("zoneID") != zone["id"]
            or not result.get("syncToken")
            or type(result.get("moreComing")) is not bool
        ):
            raise RebuildRequired("malformed change page", RebuildRequired.MALFORMED)
        for record in result["records"]:
            if record.get("serverErrorCode") or not record.get("recordName"):
                raise RebuildRequired("a changed record came back with an error", RebuildRequired.RECORDS)
            records[record["recordName"]] = record
        token = result["syncToken"]
        if len(records) > MAX_DELTA_RECORDS:
            raise RebuildRequired(f"more than {MAX_DELTA_RECORDS} changed records in one window", RebuildRequired.VOLUME)
        if not result["moreComing"]:
            if result["records"] and token in seen:
                raise RebuildRequired("change token repeated before the last page", RebuildRequired.TOKEN)
            return records, token, page
        if token in seen:
            raise RebuildRequired("change token made no progress between pages", RebuildRequired.TOKEN)
        seen.add(token)
    raise RebuildRequired(f"more than {MAX_DELTA_PAGES} change pages in one window", RebuildRequired.VOLUME)


# Records that cannot change which photos exist or what their bytes are. They are
# counted by the page and otherwise left alone. Each name was observed in a real
# change stream: people, memories and albums in a personal library; the shared
# library's own quota and its CPLLibraryInfo settings record in a shared one.
# A type that is not listed here forces a full scan rather than a guess.
IGNORED_RECORD_TYPES = frozenset(
    {
        "CPLPerson",
        "CPLMemory",
        "CPLAlbum",
        "CPLMaster",
        "CPLSharedLibraryQuota",
        "CPLLibraryInfo",
    }
)


def changed_photos(photos, route, zone, token):
    library = _cleanup_library(photos, route)
    records, token, pages = read_changes(library, zone, token)
    masters = {k: v for k, v in records.items() if v.get("recordType") == "CPLMaster"}
    pairs = {}
    removed = set()
    referenced = set()
    for key, record in records.items():
        kind = record.get("recordType")
        if kind in IGNORED_RECORD_TYPES:
            continue
        # A tombstone without a type can be a shared master. Never infer its ownership.
        if kind != "CPLAsset":
            raise RebuildRequired(f"record of type {kind or 'unknown'} is not an asset", RebuildRequired.RECORDS)
        # CloudKit may clear a field with a null value; treat it as absent.
        fields = record.get("fields") or {}
        if record.get("deleted") or any(
            (fields.get(k) or {}).get("value") for k in ("isDeleted", "isHidden", "isExpunged")
        ):
            removed.add(key)
            continue
        mid = ((fields.get("masterRef") or {}).get("value") or {}).get("recordName")
        if (
            not mid
            or not record.get("recordChangeTag")
            or (fields.get("assetDate") or {}).get("value") is None
        ):
            raise RebuildRequired("asset record without its master reference or change tag", RebuildRequired.RECORDS)
        referenced.add(mid)
        pairs[key] = mid
    if set(masters) - referenced:
        raise RebuildRequired("master changed without any asset that uses it", RebuildRequired.RECORDS)
    missing = list(referenced - set(masters))
    for start in range(0, len(missing), 100):
        batch = missing[start : start + 100]
        fetched = _cleanup_records(
            library,
            "lookup",
            {"records": [{"recordName": k, "recordType": "CPLMaster"} for k in batch]},
        )
        for master in fetched:
            if master.get("recordType") != "CPLMaster" or master.get("recordName") not in batch:
                raise RebuildRequired("master lookup returned a different record", RebuildRequired.RECORDS)
            masters[master["recordName"]] = master
    out = []
    for key, mid in pairs.items():
        master = masters.get(mid, {})
        master_fields = master.get("fields") or {}
        if master.get("deleted") or not {
            "resOriginalRes",
            "filenameEnc",
            "itemType",
        } <= master_fields.keys():
            raise RebuildRequired("master record is deleted or incomplete", RebuildRequired.RECORDS)
        if any(master_fields.get(k) is None for k in ("resOriginalRes", "filenameEnc", "itemType")):
            raise RebuildRequired("master record is deleted or incomplete", RebuildRequired.RECORDS)
        out.append(new_photo_asset(master, records[key]))
    return out, removed, token, pages


def resource_identity(master, asset, version):
    identity = f"{master}@{asset}" if version.size_key == "adjusted" else master
    return f"{identity}:{version.role.value}:{version.size_key}"


def preview_version(photos, route, asset_id, resource_key, video, *, thumbnail=False):
    """Read a display rendition from this asset's zone, independent of backup policy.

    An edited asset carries renditions of the adjustment while its master carries
    renditions of the original. Each row is shown from its own version first, then
    from the other one. PNG and similar masters have no medium rendition; Apple
    serves a large one for them, which is still far better than the thumbnail.
    """
    master_id = resource_key.split(":", 1)[0].split("@", 1)[0]
    asset, master = _cleanup_pair(_cleanup_library(photos, route), asset_id, master_id)
    prefixes = ("resVidMed", "resVidSmall") if video else ("resJPEGMed", "resJPEGLarge", "resJPEGThumb")
    if thumbnail:
        # Video cards use a still poster. Never stream a movie into the grid.
        video = False
        prefixes = ("resJPEGThumb", "resJPEGMed")
    segments = resource_key.split(":")
    records = (master, asset)
    if len(segments) >= 3 and segments[-2].startswith("edited_"):
        records = (asset, master)
    for record in records:
        for prefix in prefixes:
            fields = record["fields"]
            data = fields.get(prefix + "Res", {}).get("value") or {}
            size, url = data.get("size"), data.get("downloadURL")
            if not isinstance(size, int) or size <= 0 or not isinstance(url, str) or not url.startswith("https://"):
                continue
            mime = "image/jpeg"
            if video:
                kind = fields.get(prefix + "FileType", {}).get("value")
                mime = "video/quicktime" if kind == "com.apple.quicktime-movie" else "video/mp4"
            return url, size, mime
    return None


def cleanup_camera(photos, route, asset_id, key):
    from .camera import camera_model

    library = _cleanup_library(photos, route)
    _, master = _record_pair(library, asset_id, key.split(":", 1)[0].split("@", 1)[0])
    return camera_model(master["fields"], library.session)
