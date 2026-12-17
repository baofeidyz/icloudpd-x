"""photo_size 设置（对齐上游 icloudpd docker 的 PHOTO_SIZE 语义）。

- 候选值：original（原图，恒纳管）/ adjusted（编辑后 JPEG）/ alternative
  （替代格式）/ medium / thumb（预览级 JPEG）/ live_photo（Live Photo
  伴随视频组件）。
- 默认 original,adjusted,alternative,live_photo（original 为备份完整性
  必需不可排除；medium/thumb 为可选预览级版本）。
- **按账号设置**：settings 表 key = "photo_size:<account_id>"（JSON 字符串
  数组）；值非法/缺失/为空 → 回退默认（兼容：早于按账号化的全局
  "photo_size" 行若存在则作为次级回退）。变更只影响之后的扫描（存量资源
  不动，需重新扫描生效）。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable

logger = logging.getLogger(__name__)

PHOTO_SIZE_SETTING_PREFIX = "photo_size:"
# 早期全局键（按账号化之前的遗留）：作为按账号行的次级回退，保留一版兼容
LEGACY_GLOBAL_KEY = "photo_size"

# 候选值（对外命名与上游 icloudpd PHOTO_SIZE 一致，live_photo 对应其
# Live Photo 组件；medium/thumb 预览级为 optional 角色，绝不影响
# 「已验证备份」结论）
ALLOWED_PHOTO_SIZES: tuple[str, ...] = (
    "original",
    "adjusted",
    "alternative",
    "medium",
    "thumb",
    "live_photo",
)
# 默认：original + adjusted + alternative + live_photo（预览级默认关闭）
DEFAULT_PHOTO_SIZES: frozenset[str] = frozenset(
    {"original", "adjusted", "alternative", "live_photo"}
)


def photo_size_setting_key(account_id: int) -> str:
    return f"{PHOTO_SIZE_SETTING_PREFIX}{account_id}"


# UI 候选值 → vendor 角色键（vendor_gateway.VERSION_SPECS.role_key）
_SIZE_TO_ROLE_KEY: dict[str, str] = {
    "original": "original",
    "alternative": "original_alt",
    "adjusted": "adjusted",
    "medium": "medium",
    "thumb": "thumb",
    "live_photo": "live_motion_original",
}


def expand_config(sizes: frozenset[str] | None) -> frozenset[str] | None:
    """photo_size 配置 → vendor 角色键集合（role_for_size 的权威开关）。

    None 原样透传（= 无配置，走静态基线）；非法项忽略；恒含 original。
    """
    if sizes is None:
        return None
    out = {"original"}
    for s in sizes:
        role_key = _SIZE_TO_ROLE_KEY.get(s)
        if role_key:
            out.add(role_key)
    return frozenset(out)


def normalize_photo_sizes(value: object) -> list[str]:
    """API 入参/存储值规范化：非法项丢弃；空集 → 默认；恒包含 original。

    返回按 ALLOWED_PHOTO_SIZES 顺序排列的稳定列表（存储与展示口径一致）。
    """
    raw: set[str] = set()
    if isinstance(value, (list, tuple, set, frozenset)):
        raw = {v for v in value if isinstance(v, str)}
    sizes = (raw & set(ALLOWED_PHOTO_SIZES)) or set(DEFAULT_PHOTO_SIZES)
    sizes.add("original")  # 原图是完整性必需，不可排除
    return [s for s in ALLOWED_PHOTO_SIZES if s in sizes]


def is_valid_photo_sizes(value: object) -> bool:
    """API 校验：必须是候选值内的非空数组（不做静默修正，错误显式 400）。"""
    if not isinstance(value, list) or not value:
        return False
    return all(isinstance(v, str) and v in ALLOWED_PHOTO_SIZES for v in value)


def resolve_photo_sizes(read_setting: Callable[[], object]) -> frozenset[str]:
    """扫描/下载路径的实时解析：读设置（回调注入，DB 查询由调用方封装），
    非法/缺失回退默认。绝不抛异常（扫描不可因设置读取失败中断）。"""
    try:
        return frozenset(normalize_photo_sizes(read_setting()))
    except Exception:  # noqa: BLE001 —— 设置读取失败回退默认
        logger.warning("photo_size setting read failed; using defaults")
        return frozenset(DEFAULT_PHOTO_SIZES)


def photo_sizes_from_settings_row(raw: object) -> frozenset[str]:
    """settings 表 value（JSON 字符串数组）→ 生效集合。"""
    try:
        value = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except (TypeError, ValueError):
        return frozenset(DEFAULT_PHOTO_SIZES)
    return frozenset(normalize_photo_sizes(value))
