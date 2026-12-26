"""本地已有文件索引（扫描阶段，spec §9 的 SIZE_MATCH 来源）。

原则：
- 只读遍历备份目录（StorageRoot），按「文件名(小写) + 大小」匹配本次扫描
  的云端资源；启发式匹配绝不冒充字节级核验 —— 写入 verify_level=SIZE_MATCH，
  不计完成度（完成度要求 ≥ TRANSFER_VERIFIED，由用户手动「重新校验」升级）。
- 幂等：按 (storage_root_id, relative_path) 唯一约束 upsert；已核验
  （≥ TRANSFER_VERIFIED）的行不降级。
- mtime_ns 必须写 None：scrub 的 mtime 快速筛查（scrub.py）在 mtime 一致时
  跳过哈希，写了 mtime 会让无基线行永远跳过、无法定基线升级。
- 同名同大小多候选（连拍/共享母版）保持未索引并计数，绝不猜（迁移 T09 纪律）。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from backend.app.domain.enums import LocalFileState, VerifyLevel
from backend.app.lifecycle import stopping
from backend.app.persistence.models import (
    CloudResource,
    LocalFile,
    ScanAssetResource,
    StorageRoot,
)

logger = logging.getLogger(__name__)

IGNORED_NAMES = {".DS_Store", "Thumbs.db"}
_CHUNK_COMMIT = 500  # 分批提交（短事务纪律，对齐 _persist_page）

# 下载器跨资源同名去重后缀：-<hash8(external_resource_key)>（downloader._dedup_name）
_DEDUP_SUFFIX_RE = re.compile(r"^(?P<stem>.+)-[0-9a-f]{8}(?P<ext>\.[^.]+)$")


@dataclass
class LocalIndexCounts:
    scanned_files: int = 0  # 遍历到的常规文件（不含 .part-/.corrupt- 等）
    indexed: int = 0  # 新建或更新的 SIZE_MATCH 行
    already_tracked: int = 0  # 路径已有 ≥ TRANSFER_VERIFIED 行（不降级）
    ambiguous: int = 0  # 同名同大小多候选，不猜
    unmatched: int = 0  # 无（名+大小）候选
    skipped: int = 0  # 符号链接 / 逃逸路径 / 不可读
    scanned_bytes: int = 0  # 遍历到的常规文件总字节数（不含 .part-/.corrupt- 等）


@dataclass
class DiskTotals:
    """备份目录占用快照（按存储根聚合）。

    仪表盘「已下载体积」按云端记录的文件大小计算，天然不会超过云端总量——
    目录里那些不属于当前 iCloud 图库的文件在别处完全不可见。这里把目录的
    实际占用量出来：总量，以及其中匹配到本次扫描目标集（属于当前图库）的部分。

    同一存储根可能被多个图库目标各遍历一遍（personal/shared 指向同一目录时）：
    总量以最后一次遍历为准，图库内文件按路径取并集。
    """

    files: int = 0
    bytes: int = 0
    account_ids: list[int] = field(default_factory=list)  # 使用该存储根的账号
    walked: bool = False  # 是否已被遍历过（False = 该根本次扫描没有可用的占用数据）
    _in_scope: dict[str, int] = field(default_factory=dict)  # 相对路径 → 字节数

    @property
    def in_scope_files(self) -> int:
        return len(self._in_scope)

    @property
    def in_scope_bytes(self) -> int:
        return sum(self._in_scope.values())

    def snapshot(self) -> dict:
        """可 JSON 序列化的快照（文件数/字节数：总量、图库内、图库外）。"""
        return {
            "files": self.files,
            "bytes": self.bytes,
            "in_scope_files": self.in_scope_files,
            "in_scope_bytes": self.in_scope_bytes,
            "outside_files": max(0, self.files - self.in_scope_files),
            "outside_bytes": max(0, self.bytes - self.in_scope_bytes),
        }


def build_resource_index(
    session: Session, scan_run_id: int
) -> dict[tuple[str, int], list[int]]:
    """本次扫描运行的目标资源索引：(小写文件名, 期望大小) → 资源 id 列表。

    一次 join 查询取本 run 成员资源（不做 IN 展开，风格同
    repos.load_completion_inputs）。无法诚实匹配的资源（缺文件名/大小）跳过。
    """
    rows = session.execute(
        select(CloudResource.original_filename, CloudResource.expected_size, CloudResource.id)
        .join(ScanAssetResource, ScanAssetResource.resource_id == CloudResource.id)
        .where(ScanAssetResource.scan_id == scan_run_id, ~CloudResource.external_resource_key.endswith(":adjusted"))
        .distinct()
    ).all()
    index: dict[tuple[str, int], list[int]] = {}
    for name, size, rid in rows:
        if not name or size is None:
            continue
        index.setdefault((name.lower(), int(size)), []).append(rid)
    return index


def index_storage_root(
    session_factory: sessionmaker[Session],
    *,
    storage_root_id: int,
    resource_index: dict[tuple[str, int], list[int]],
    on_progress: Callable[[dict], None] | None = None,
    disk: DiskTotals | None = None,
) -> LocalIndexCounts:
    """遍历存储根目录，把匹配到的已有文件 upsert 为 SIZE_MATCH 的 local_file。

    纯 stat 级（不哈希）；每 500 文件提交一次并回调进度。
    传入 disk 时顺带累计目录占用（总量 + 图库内部分），见 DiskTotals。
    """
    counts = LocalIndexCounts()
    with session_factory() as session:
        root_row = session.get(StorageRoot, storage_root_id)
        if root_row is None:
            return counts
        root = Path(root_row.root_path).resolve()

        def _emit() -> None:
            if on_progress is not None:
                on_progress({
                    "phase": "local_indexing",
                    "scanned": counts.scanned_files,
                    "indexed": counts.indexed,
                    "unmatched": counts.unmatched,
                })

        pending = 0

        def _flush() -> None:
            nonlocal pending
            session.commit()
            pending = 0
            _emit()

        for file_path in _walk(root):
            if stopping.is_set():
                break
            counts.scanned_files += 1
            try:
                stat = file_path.stat()
            except OSError:
                counts.skipped += 1
                continue
            counts.scanned_bytes += stat.st_size
            relative = str(file_path.relative_to(root))
            rid = _match_resource(file_path.name, stat.st_size, resource_index)
            if rid is _AMBIGUOUS:
                counts.ambiguous += 1
                continue
            if rid is None:
                counts.unmatched += 1
                continue

            existing = session.scalars(
                select(LocalFile).where(
                    LocalFile.storage_root_id == storage_root_id,
                    LocalFile.relative_path == relative,
                )
            ).first()
            if existing is not None:
                if _strength(existing.verify_level) >= _strength(
                    VerifyLevel.TRANSFER_VERIFIED.value
                ):
                    counts.already_tracked += 1  # 已核验行不降级
                    if disk is not None:
                        disk._in_scope[relative] = stat.st_size
                    continue
                existing.resource_id = rid
                existing.size_bytes = stat.st_size
                existing.verify_level = VerifyLevel.SIZE_MATCH.value
                existing.sha256 = None
                existing.mtime_ns = None  # 关键：放行 scrub 快速筛查，允许定基线
                existing.verified_at = None
                existing.state = LocalFileState.ACTIVE.value
            else:
                session.add(
                    LocalFile(
                        resource_id=rid,
                        storage_root_id=storage_root_id,
                        relative_path=relative,
                        size_bytes=stat.st_size,
                        sha256=None,
                        verify_level=VerifyLevel.SIZE_MATCH.value,
                        state=LocalFileState.ACTIVE.value,
                        mtime_ns=None,  # 关键：同上
                        verified_at=None,
                    )
                )
            counts.indexed += 1
            if disk is not None:
                disk._in_scope[relative] = stat.st_size
            pending += 1
            if pending >= _CHUNK_COMMIT:
                _flush()
        if pending:
            _flush()
    if disk is not None:
        disk.walked = True
        disk.files = counts.scanned_files
        disk.bytes = counts.scanned_bytes
    return counts


# ---------- 内部 ----------


_AMBIGUOUS = object()


def _strength(level: str) -> int:
    try:
        return VerifyLevel.strength(VerifyLevel(level))
    except ValueError:
        return -1


def _match_resource(
    filename: str, size: int, resource_index: dict[tuple[str, int], list[int]]
) -> int | object | None:
    """（小写文件名, 大小）精确匹配；0 命中时再去重后缀重试一次。

    返回资源 id；多候选返回 _AMBIGUOUS 哨兵；无候选返回 None。
    """
    candidates = resource_index.get((filename.lower(), size), [])
    if len(candidates) > 1:
        return _AMBIGUOUS
    if len(candidates) == 1:
        return candidates[0]
    # 下载器去重约定：IMG_1234-1a2b3c4d.HEIC → 去掉 -<8hex> 后按原名重查
    m = _DEDUP_SUFFIX_RE.match(filename)
    if m:
        original = f"{m.group('stem')}{m.group('ext')}".lower()
        candidates = resource_index.get((original, size), [])
        if len(candidates) > 1:
            return _AMBIGUOUS
        if len(candidates) == 1:
            return candidates[0]
    return None


def _walk(root: Path):
    """安全遍历：不跟随符号链接、拒逃逸路径、跳过临时/系统文件（对齐迁移 _walk）。"""
    if not root.is_dir():
        return
    yield from _walk_inner(root, root)


def _walk_inner(root: Path, current: Path):
    try:
        entries = sorted(current.iterdir())
    except OSError:
        logger.warning("unreadable dir skipped: %s", current)
        return
    for entry in entries:
        if entry.name in IGNORED_NAMES or entry.name == ".icloudpd-history":
            continue
        if entry.name.startswith(".part-") or entry.name.startswith(".corrupt-"):
            continue  # 下载临时文件 / 已隔离文件，不参与匹配
        if entry.is_symlink():
            logger.warning("symlink skipped: %s", entry)
            continue
        try:
            resolved = entry.resolve()
        except OSError:
            continue
        if root not in resolved.parents and resolved != root:
            logger.warning("path escapes storage root, skipped: %s", entry)
            continue
        if entry.is_dir():
            yield from _walk_inner(root, entry)
        elif entry.is_file():
            yield entry
