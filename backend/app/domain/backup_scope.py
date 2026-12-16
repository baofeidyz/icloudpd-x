"""备份范围选择（按库 / 相簿勾选）。

范围配置持久化在 settings 表（key = scope:<account_id>），JSON：

    {
      "personal_mode": "all" | "albums" | "none",
      "personal_albums": ["<相簿路径>", ...],
      "shared_libraries": ["<共享图库名>", ...]
    }

未配置 → 仅个人图库全部（primary-library），与旧单库行为完全兼容。

解析产物是一组 ScanTarget：每个 target 对应一个 Library 行与一次独立
ScanRun（指针/确认扫描/完成判定均按 target 粒度）。相簿模式的多相簿
合并进同一个个人库 target（一次运行多路由）——同库资产不重复纳管，
库间的重复资产跨 target 天然隔离。
"""

from __future__ import annotations

from dataclasses import dataclass, field

SCOPE_SETTING_PREFIX = "scope:"
PRIMARY_LIBRARY_ID = "primary-library"

VALID_PERSONAL_MODES = ("all", "albums", "none")


@dataclass(frozen=True)
class ScanTarget:
    """一次扫描动作的一个枚举目标（= 一个 Library 行 + 一组适配器路由）。"""

    external_library_id: str
    scope: str  # Library.scope 标签（personal / shared_library）
    routes: list[str] = field(default_factory=list)


def scope_setting_key(account_id: int) -> str:
    return f"{SCOPE_SETTING_PREFIX}{account_id}"


def parse_scope_config(raw: object) -> dict:
    """规范化并校验范围配置；非法字段一律丢弃（诚实默认：全量个人图库）。"""
    if not isinstance(raw, dict):
        return {"personal_mode": "all", "personal_albums": [], "shared_libraries": []}

    mode = raw.get("personal_mode")
    if mode not in VALID_PERSONAL_MODES:
        mode = "all"

    def _str_list(value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        return [item for item in value if isinstance(item, str) and item.strip()]

    albums = _str_list(raw.get("personal_albums"))
    shared = _str_list(raw.get("shared_libraries"))
    return {
        "personal_mode": mode,
        "personal_albums": sorted(dict.fromkeys(albums)),
        "shared_libraries": sorted(dict.fromkeys(shared)),
    }


def scope_targets(config: dict) -> list[ScanTarget]:
    """范围配置 → 扫描目标列表（每个 target 一次 ScanRun）。"""
    config = parse_scope_config(config)
    targets: list[ScanTarget] = []

    if config["personal_mode"] == "albums" and config["personal_albums"]:
        routes = [f"album:{path}" for path in config["personal_albums"]]
        targets.append(
            ScanTarget(
                external_library_id=PRIMARY_LIBRARY_ID,
                scope="personal",
                routes=routes,
            )
        )
    elif config["personal_mode"] != "none":
        # none：不扫描个人图库（仅备份勾选的共享图库）
        targets.append(
            ScanTarget(
                external_library_id=PRIMARY_LIBRARY_ID,
                scope="personal",
                routes=["library"],
            )
        )

    for name in config["shared_libraries"]:
        targets.append(
            ScanTarget(
                external_library_id=f"shared-lib:{name}",
                scope="shared_library",
                routes=[f"shared-lib:{name}"],
            )
        )
    return targets


def selected_library_ids(config: dict) -> list[str]:
    """当前范围内所有 Library.external_library_id（范围外标记用）。"""
    return [t.external_library_id for t in scope_targets(config)]
