"""资源身份与版本键（spec §5/§6）。

规则：
- 外部身份永远以 (library 命名空间, 外部键) 复合形式使用。
- 版本键优先取上游稳定标识；缺失时构造【明确标注为推断】的键，
  该类资源的版本变化检测状态必须标为不确定。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

INFERENCE_PREFIX = "inference:"


@dataclass(frozen=True, slots=True)
class VersionKey:
    """资源版本键。inferred=True 时，任何"版本未变化"的结论都视为不确定。"""

    value: str
    inferred: bool

    @property
    def version_detection_certain(self) -> bool:
        return not self.inferred

    def __str__(self) -> str:  # pragma: no cover - 展示辅助
        return self.value


def stable_version_key(stable_id: str) -> VersionKey:
    """上游提供稳定版本标识（如明确的 revision/checksum ID）时使用。"""
    if not stable_id:
        raise ValueError("stable_id must not be empty")
    if stable_id.startswith(INFERENCE_PREFIX):
        raise ValueError("stable_id must not use the reserved inference prefix")
    return VersionKey(value=stable_id, inferred=False)


def inferred_version_key(
    *,
    size: int | None,
    role: str,
    filename: str | None,
    checksum: str | None = None,
) -> VersionKey:
    """无稳定版本标识时，依据可得元数据构造推断键。

    推断键只能证明"这些字段组合没变"，不能证明内容未变 —— 调用方
    必须据此把状态标为不确定（coverage/UI/完成判定均不得视为已验证）。
    """
    parts = [str(size if size is not None else "?"), role, filename or "?", checksum or "?"]
    digest = hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]
    return VersionKey(value=f"{INFERENCE_PREFIX}{digest}", inferred=True)


def opaque_account_key(apple_account_identifier: str, salt: str) -> str:
    """账户标识单向摘要：数据库不存明文账户名（spec §5 account 表约束）。"""
    if not apple_account_identifier or not salt:
        raise ValueError("identifier and salt are required")
    return hashlib.sha256(f"{salt}\x00{apple_account_identifier}".encode()).hexdigest()


def normalize_external_asset_id(external_asset_id: str) -> str:
    """外部 Asset ID 规范化：去除空白；禁止空值（身份缺失必须显式失败）。"""
    normalized = external_asset_id.strip()
    if not normalized:
        raise ValueError("external asset id must not be empty")
    return normalized
