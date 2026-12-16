"""目标路径策略：防穿越、限制符号链接、Unicode/特殊字符处理（spec §10）。

下载路径确定性：同 (resource_key, version_key) 的目标路径恒定，
崩溃后的孤儿文件可被原子 rename 安全覆盖（同资源、非静默跨资源覆盖）。
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path, PurePosixPath

_UNSAFE = re.compile(r"[\\\x00-\x1f/:*?\"<>|]")
MAX_FILENAME_LEN = 180


def sanitize_filename(name: str) -> str:
    """清洗文件名：剥离路径分量与控制字符；消解 .. 序列；空名回退为哈希。"""
    stripped = _UNSAFE.sub("_", name)
    stripped = re.sub(r"\.{2,}", "_", stripped).strip(" .")
    if not stripped:
        stripped = "unnamed_" + hashlib.sha256(name.encode()).hexdigest()[:12]
    if len(stripped) > MAX_FILENAME_LEN:
        stem = Path(stripped).stem[: MAX_FILENAME_LEN - 12]
        suffix = Path(stripped).suffix
        stripped = f"{stem}{suffix}"
    return stripped


def build_relative_path(filename: str) -> str:
    """确定性相对路径：原始文件名（经清洗，无资源键/版本前缀）。

    - 2026-12 变更：不再嵌入 resource_key/version_tag 前缀（用户要求按原始
      文件名落盘）。跨资源同名冲突由下载器在执行时做确定性去重
      （同名不同资源 → 追加 -<hash8>，见 ResourceDownloader）。
    - 返回 PurePosixPath 语义（存储层统一 / 分隔）。
    """
    return str(PurePosixPath(sanitize_filename(filename)))


def validate_relative_path(root: Path, relative_path: str) -> Path:
    """解析并校验路径不逃逸 root；拒绝符号链接分量。返回绝对路径。"""
    root = root.resolve()
    candidate = (root / relative_path).resolve()
    if candidate != root and root not in candidate.parents:
        raise ValueError(f"path escapes storage root: {relative_path}")
    return candidate
