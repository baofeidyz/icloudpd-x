"""旧 icloudpd 目录迁移（spec §10）。

原则：
- 只读扫描，不复制/移动/重命名；dry-run 先行，用户确认后仅纳管匹配记录。
- 匹配分级：CONTENT_VERIFIED（可信云端 checksum 一致）> HEURISTIC（名+大小+…）
  > AMBIGUOUS（多候选）/ UNVERIFIED。同名同大小绝不自动强验证（T09）。
- 路径防穿越、限制符号链接；Unicode/大小写/特殊字符透传。
- 未强验证候选按策略重下到独立路径（下载路径确定性，天然不覆盖旧文件）。
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from backend.app.domain.enums import MatchLevel, MigrationCandidateState
from backend.app.persistence.models import CloudResource, MigrationCandidate

logger = logging.getLogger(__name__)

MAX_SYMLINK_DEPTH = 0  # 不跟随任何符号链接
IGNORED_NAMES = {".DS_Store", "Thumbs.db"}


@dataclass
class MigrationCounts:
    total_files: int = 0
    matched: int = 0
    content_verified: int = 0
    ambiguous: int = 0
    unmatched: int = 0
    skipped: int = 0  # 非法路径/符号链接等


class LegacyDirectoryScanner:
    def __init__(self, session_factory: sessionmaker[Session], legacy_root: str) -> None:
        self.session_factory = session_factory
        self.root = Path(legacy_root)
        # 候选作用域键（多 legacy root 隔离，审计主题 B4）：
        # upsert/清理/apply 均按 (legacy_root, relative_path)，不同根互不覆盖
        self._root_key = str(self.root)

    # ---------- 只读遍历 ----------

    def iter_files(self):
        """安全遍历：不跟随符号链接，跳过非法/逃逸路径。"""
        root = self.root.resolve()
        if not root.is_dir():
            raise ValueError(f"legacy root not a directory: {self.root}")
        yield from self._walk(root, root)

    def _walk(self, root: Path, current: Path):
        try:
            entries = sorted(current.iterdir())
        except OSError:
            logger.warning("unreadable dir skipped: %s", current)
            return
        for entry in entries:
            if entry.name in IGNORED_NAMES:
                continue
            if entry.is_symlink():
                logger.warning("symlink skipped: %s", entry)
                continue
            try:
                resolved = entry.resolve()
            except OSError:
                continue
            if root not in resolved.parents and resolved != root:
                logger.warning("path escapes legacy root, skipped: %s", entry)
                continue
            if entry.is_dir():
                yield from self._walk(root, entry)
            elif entry.is_file():
                yield entry

    # ---------- 匹配 ----------

    def preview(self) -> MigrationCounts:
        """dry-run：生成 migration_candidate 记录与计数。可重复执行（幂等）。

        每次预览以本次扫描结果为准重建【本 root】候选：只清理本 root 下本次
        目录已不存在的旧候选（多 root 隔离，审计主题 B4）——其他 root 的候选
        不受影响。清理用主键分块删除，不以全量路径集展开 SQL 绑定参数。
        """
        counts = MigrationCounts()
        with self.session_factory() as session:
            index = _resource_index(session)
            current_relative_paths: set[str] = set()
            for file_path in self.iter_files():
                counts.total_files += 1
                try:
                    stat = file_path.stat()
                except OSError:
                    counts.skipped += 1
                    continue
                candidates = index.get(file_path.name.lower(), [])
                size_matches = [c for c in candidates if c.expected_size == stat.st_size]

                if not candidates:
                    level, rid, reason = MatchLevel.UNVERIFIED, None, "no filename match"
                elif len(size_matches) == 1:
                    c = size_matches[0]
                    rid = c.id
                    if c.checksum_verified_semantics and c.checksum_value:
                        digest = _sha256_of_file(file_path)  # 流式分块，不整读大文件
                        if digest == c.checksum_value:
                            level, reason = MatchLevel.CONTENT_VERIFIED, "cloud checksum matched"
                        else:
                            # 名+大小相同但内容不同 —— 绝不强验证（T09）
                            level, reason = (
                                MatchLevel.AMBIGUOUS,
                                "same name+size, different bytes; kept unverified",
                            )
                    else:
                        level, reason = (
                            MatchLevel.HEURISTIC,
                            "name+size match; cloud checksum semantics unverified",
                        )
                elif len(size_matches) > 1:
                    rid, level, reason = None, MatchLevel.AMBIGUOUS, f"{len(size_matches)} size-matched candidates"
                else:
                    rid, level, reason = None, MatchLevel.HEURISTIC, "name match only, size differs"

                if level is MatchLevel.CONTENT_VERIFIED:
                    counts.content_verified += 1
                elif level in (MatchLevel.HEURISTIC,):
                    counts.matched += 1
                elif level is MatchLevel.AMBIGUOUS:
                    counts.ambiguous += 1
                else:
                    counts.unmatched += 1

                relative = str(file_path.relative_to(self.root.resolve()))
                current_relative_paths.add(relative)
                _upsert_candidate(
                    session, self._root_key, rid, relative, level, reason
                )
            # 清理陈旧候选：仅限本 root，且本次扫描仍存在的路径保留（幂等重建语义）
            _delete_stale_candidates(session, self._root_key, current_relative_paths)
            session.commit()
        return counts

    def apply_confirmed(self, candidate_ids: list[int], storage_root_id: int) -> int:
        """用户确认后纳管 CONTENT_VERIFIED 候选：写入 local_file 映射（只读纳管）。

        v0.1 不移动/不删除文件；未验证候选保持原样，按策略另行重下到独立路径。
        多 root 隔离：不属于本 scanner root 的候选 id 直接拒绝（防跨 root 误纳管）。
        """
        from backend.app.persistence.models import LocalFile, StorageRoot

        applied = 0
        root = Path(self.root)
        with self.session_factory() as session, session.begin():
            if session.get(StorageRoot, storage_root_id) is None:
                raise ValueError(f"storage root {storage_root_id} not found")
            for cid in candidate_ids:
                cand = session.get(MigrationCandidate, cid)
                if cand is None or cand.state == MigrationCandidateState.APPLIED.value:
                    continue
                if cand.match_level != MatchLevel.CONTENT_VERIFIED.value or cand.resource_id is None:
                    continue
                # root 归属校验：candidate id 被跨 root 误传时不产生 local_file
                if (cand.legacy_root or "") != self._root_key:
                    logger.warning(
                        "migration candidate %s belongs to other legacy root (%r), skipped",
                        cid, cand.legacy_root,
                    )
                    continue
                # apply 前再次核验：文件仍存在且内容一致（不信任 preview 时刻）
                path = root / cand.relative_path
                if not path.is_file():
                    continue
                resource = session.get(CloudResource, cand.resource_id)
                digest = _sha256_of_file(path)  # 流式分块，不整读大文件
                if resource.checksum_value and digest != resource.checksum_value:
                    cand.reason = "apply-time recheck failed; content changed"
                    continue
                existing = session.scalars(
                    select(LocalFile).where(
                        LocalFile.storage_root_id == storage_root_id,
                        LocalFile.relative_path == cand.relative_path,
                    )
                ).first()
                if existing is None:
                    session.add(
                        LocalFile(
                            resource_id=cand.resource_id,
                            storage_root_id=storage_root_id,
                            relative_path=cand.relative_path,
                            size_bytes=path.stat().st_size,
                            sha256=digest,
                            verify_level="REMOTE_HASH_VERIFIED",
                            state="ACTIVE",
                            verified_at=datetime.now(UTC),
                        )
                    )
                cand.state = MigrationCandidateState.APPLIED.value
                applied += 1
        return applied


# ---------- 辅助 ----------

_HASH_BLOCK = 1 << 20  # 1 MiB：流式哈希块大小（绝不整读大文件）


def _sha256_of_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(_HASH_BLOCK), b""):
            digest.update(block)
    return digest.hexdigest()


def _resource_index(session: Session) -> dict[str, list[CloudResource]]:
    resources = session.scalars(select(CloudResource)).all()
    index: dict[str, list[CloudResource]] = {}
    for r in resources:
        if r.original_filename:
            index.setdefault(r.original_filename.lower(), []).append(r)
    return index


def _delete_stale_candidates(
    session: Session, legacy_root: str, current_relative_paths: set[str]
) -> None:
    """删除【本 root】内本次扫描已不存在的候选（幂等重建语义）。

    主键分块删除（块 ≤ 500）而非 NOT IN 全量路径展开：候选路径集可达数万，
    会撞 SQLite 32766 绑定参数上限；其他 root 的候选不受影响。
    """
    rows = session.execute(
        select(MigrationCandidate.id, MigrationCandidate.relative_path).where(
            MigrationCandidate.legacy_root == legacy_root
        )
    ).all()
    stale_ids = [rid for rid, rel in rows if rel not in current_relative_paths]
    for start in range(0, len(stale_ids), 500):
        chunk = stale_ids[start : start + 500]
        session.execute(
            delete(MigrationCandidate).where(MigrationCandidate.id.in_(chunk))
        )


def _upsert_candidate(
    session: Session,
    legacy_root: str,
    resource_id: int | None,
    relative: str,
    level: MatchLevel,
    reason: str,
) -> None:
    existing = session.scalars(
        select(MigrationCandidate).where(
            MigrationCandidate.legacy_root == legacy_root,
            MigrationCandidate.relative_path == relative,
        )
    ).first()
    if existing is None:
        session.add(
            MigrationCandidate(
                resource_id=resource_id,
                legacy_root=legacy_root,
                relative_path=relative,
                match_level=level.value,
                state=MigrationCandidateState.DISCOVERED.value,
                reason=reason,
            )
        )
    else:
        existing.match_level = level.value
        existing.reason = reason
        existing.resource_id = resource_id
    _ = datetime.now(UTC)
