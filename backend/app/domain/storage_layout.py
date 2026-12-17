"""存储布局：个人图库与共享图库的落盘目录（相对存储根）。

布局配置持久化在 settings 表（key = layout:<account_id>），JSON：

    {"personal_dir": "/photos/personal", "shared_dir": "/photos/shared",
     "dir_structure": "year_month", "dir_template": ""}

- 目录即最终目录：用户指定的目录就是落盘目录，应用绝不自作主张追加
  personal/shared 之类的默认子目录；未指定（空）= 存储根本身；
- 子层级只由 dir_structure 产生：year_month 追加 YYYY/MM；flat 追加
  任何子目录；custom 按 dir_template 渲染（token：{year} {month} {day}，
  / 分隔层级；每层必须含至少一个 token，非法模板诚实回退平铺）；
- 注意：personal 与 shared 均未指定时同落存储根（两类资产混放）——
  需要区隔请显式设置各自目录；
- 存量文件不动：已有 LocalFile.relative_path 原样保留，仅新下载按布局落盘。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, tzinfo
from pathlib import Path

from backend.app.domain.path_policy import sanitize_filename

LAYOUT_SETTING_PREFIX = "layout:"
# 未指定目录 → 存储根本身（绝不发明 personal/shared 之类默认子目录；
# 两类资产同根会混放，需要区隔请显式设置各自目录）
DEFAULT_PERSONAL_DIR = ""
DEFAULT_SHARED_DIR = ""
SHARED_ZONE_PREFIX = "SharedSync-"

VALID_DIR_STRUCTURES = ("flat", "year_month", "custom")
# 产品默认按拍摄时间（年/月）落盘；显式保存过 flat 的旧配置不受影响
DEFAULT_DIR_STRUCTURE = "year_month"

# 自定义模板：token 白名单 + 每层至少一个 token + 层数上限
MAX_TEMPLATE_DEPTH = 4
_TOKEN_OK = re.compile(r"\{(year|month|day)\}")
_TOKEN_UNKNOWN = re.compile(r"\{(?!year\}|month\}|day\})[^{}]*\}")


def layout_setting_key(account_id: int) -> str:
    return f"{LAYOUT_SETTING_PREFIX}{account_id}"


def is_absolute_dir(value: str) -> bool:
    return value.startswith("/") and ".." not in Path(value).parts


def parse_layout_config(raw: object, root_path: str | None = None) -> dict:
    """规范化布局配置。

    - 绝对路径（目录选择框给出）：原样接受（/ 开头、无 .. 穿越）；
    - 相对路径（旧数据/手工输入）：视为存储根下的子目录名，清洗后与 root_path
      拼成绝对路径；root_path 未知时保持相对（读取端再解析）；
    - 非法输入回退默认（与范围配置的诚实默认一致）；
    - dir_structure 非法/缺失值一律回退默认（year_month）。
    """
    if not isinstance(raw, dict):
        raw = {}

    def _resolve(value: object, default: str) -> str:
        if not isinstance(value, str) or not value.strip():
            # 未指定 → 存储根本身（default 为空 = 不追加任何子目录）
            if root_path:
                return str(Path(root_path) / default) if default else root_path
            return default
        value = value.strip()
        if is_absolute_dir(value):
            return value
        cleaned = sanitize_filename(value)
        if root_path:
            return str(Path(root_path) / cleaned)
        return cleaned

    structure = raw.get("dir_structure")
    if structure not in VALID_DIR_STRUCTURES:
        structure = DEFAULT_DIR_STRUCTURE

    return {
        "personal_dir": _resolve(raw.get("personal_dir"), DEFAULT_PERSONAL_DIR),
        "shared_dir": _resolve(raw.get("shared_dir"), DEFAULT_SHARED_DIR),
        "dir_structure": structure,
        "dir_template": normalize_dir_template(raw.get("dir_template")),
    }


def normalize_dir_template(value: object) -> str:
    """规范化自定义目录模板；非法输入 → ""（诚实回退平铺）。

    规则：
    - "/" 分隔层级，1–4 层；首尾 "/" 剥离；
    - 每层必须含至少一个 token（{year} / {month} / {day}），避免落成静态目录；
    - 未知 token（如 {foo}）整条拒绝；渲染时各分量再经 sanitize_filename 兜底。
    """
    if not isinstance(value, str):
        return ""
    value = value.strip().strip("/")
    if not value:
        return ""
    parts = [p for p in value.split("/") if p]
    if not (1 <= len(parts) <= MAX_TEMPLATE_DEPTH):
        return ""
    for part in parts:
        if not _TOKEN_OK.search(part) or _TOKEN_UNKNOWN.search(part):
            return ""
    return "/".join(parts)


def asset_date_from_metadata(metadata: object) -> datetime | None:
    """从资源 metadata（metadata_json 解析产物）提取拍摄时间；缺失/非法 → None。"""
    if not isinstance(metadata, dict):
        return None
    raw = metadata.get("asset_date")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def date_relative_prefix(asset_date: datetime | None, *, tz: tzinfo) -> str:
    """拍摄时间 → YYYY/MM 两级目录（显式时区；拍摄时间缺失 → 平铺根目录）。

    tz 必须显式传入（审计遗留修复）：不再依赖 `.astimezone()` 的宿主进程
    隐式本地时区——跨时区部署/测试的目录结构因此确定可复现。
    """
    if asset_date is None:
        return ""
    local = asset_date.astimezone(tz) if asset_date.tzinfo else asset_date
    return f"{local.year:04d}/{local.month:02d}"


def structure_prefix(layout: dict, metadata: object, *, tz: tzinfo) -> str:
    """布局配置 + 资源元数据 → 该资源在布局目录下的相对子目录前缀。

    - 目录即最终目录：不再按图库名追加子目录；
    - flat → 无前缀；year_month → YYYY/MM；
    - custom → 按 dir_template 渲染；模板非法或拍摄时间缺失时诚实回退无前缀（不猜测）。
    """
    structure = layout.get("dir_structure")
    if structure == "year_month":
        return date_relative_prefix(asset_date_from_metadata(metadata), tz=tz)
    if structure == "custom":
        return render_dir_template(
            layout.get("dir_template"), asset_date_from_metadata(metadata), tz=tz
        )
    return ""


def render_dir_template(template: object, asset_date: datetime | None, *, tz: tzinfo) -> str:
    """按拍摄时间渲染自定义模板 → 相对子目录；模板非法或时间缺失 → ""。"""
    template = normalize_dir_template(template)
    if not template or asset_date is None:
        return ""
    local = asset_date.astimezone(tz) if asset_date.tzinfo else asset_date
    parts = []
    for part in template.split("/"):
        rendered = (
            part.replace("{year}", f"{local.year:04d}")
            .replace("{month}", f"{local.month:02d}")
            .replace("{day}", f"{local.day:02d}")
        )
        rendered = sanitize_filename(rendered)
        if rendered:
            parts.append(rendered)
    return "/".join(parts)


def asset_metadata_with_date(metadata: dict | None, asset_date: datetime | None) -> dict:
    """把拍摄时间并入资源 metadata（适配器落盘用）；无拍摄时间 → 原样返回。"""
    base = dict(metadata) if metadata else {}
    if asset_date is not None:
        base["asset_date"] = asset_date.isoformat()
    return base


def metadata_json_with_date(metadata_json: str | None, asset_date: datetime | None) -> str | None:
    """把拍摄时间并入已序列化的 metadata_json（读取端兜底用）；解析失败原样返回。"""
    if asset_date is None:
        return metadata_json
    try:
        data = json.loads(metadata_json) if metadata_json else {}
    except (TypeError, ValueError):
        return metadata_json
    if not isinstance(data, dict):
        return metadata_json
    data.setdefault("asset_date", asset_date.isoformat())
    return json.dumps(data)
