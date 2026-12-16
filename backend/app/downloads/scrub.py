"""周期性本地校验（scrub，spec §9）。

- mtime/size 快速筛查只是优化：命中的文件才重算 SHA-256 与基线比对。
- 媒体可解码性检测不能替代字节校验（本模块只做字节校验）。
- 校验失败 → CORRUPT：保留异常原件（隔离重命名），生成修复下载任务（T10）。
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import func, select, tuple_
from sqlalchemy.orm import Session, sessionmaker

from backend.app.domain.enums import LocalFileState, VerifyLevel
from backend.app.domain.path_policy import validate_relative_path
from backend.app.jobs.queue import TaskQueue
from backend.app.persistence.models import LocalFile, StorageRoot

logger = logging.getLogger(__name__)


@dataclass
class ScrubReport:
    checked: int = 0
    fast_screen_hit: int = 0
    confirmed_ok: int = 0
    corrupt: list[int] = field(default_factory=list)  # local_file ids
    repair_task_ids: list[int] = field(default_factory=list)
    missing_on_disk: list[int] = field(default_factory=list)


class ScrubService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        queue: TaskQueue,
        batch_limit: int = 1000,
    ) -> None:
        self.session_factory = session_factory
        self.queue = queue
        self.batch_limit = batch_limit
        # 轮转锚点：上一批次最后一条的 (verified_at|epoch, id)——keyset 分页锚点；
        # None 表示从头开始。重启归零可接受（仍最终全覆盖）。
        self._anchor: tuple[datetime, int] | None = None

    def run(self) -> ScrubReport:
        report = ScrubReport()
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        with self.session_factory() as session:
            # 按 (verified_at, id) 升序（NULL 视作 epoch 优先，最久未校验先查）
            # + keyset 游标轮转：纯 LIMIT 会固定队头——快筛命中的文件不更新
            # verified_at，会永久占住名额，尾部文件永不被校验；游标推进让全部
            # 文件多轮内被覆盖。全量重算 ok 的文件 verified_at=now 自然沉底。
            sort_key = (func.coalesce(LocalFile.verified_at, epoch), LocalFile.id)
            query = (
                select(LocalFile)
                .where(LocalFile.state == LocalFileState.ACTIVE.value)
                .order_by(*sort_key)
                .limit(self.batch_limit)
            )
            if self._anchor is not None:
                query = query.where(
                    tuple_(
                        func.coalesce(LocalFile.verified_at, epoch), LocalFile.id
                    ) > self._anchor
                )
            files = session.scalars(query).all()
            if not files and self._anchor is not None:
                # 锚点之后无剩余 → 本轮直接回绕到队头（最久未校验的一批）
                self._anchor = None
                files = session.scalars(
                    select(LocalFile)
                    .where(LocalFile.state == LocalFileState.ACTIVE.value)
                    .order_by(*sort_key)
                    .limit(self.batch_limit)
                ).all()
            if files:
                last = files[-1]
                self._anchor = (last.verified_at or epoch, last.id)
            for lf in files:
                report.checked += 1
                outcome = self._check_file(session, lf)
                if outcome == "corrupt":
                    report.corrupt.append(lf.id)
                elif outcome == "missing":
                    report.missing_on_disk.append(lf.id)

        # CORRUPT → 生成修复任务
        for rid in report.corrupt:
            with self.session_factory() as session:
                lf = session.get(LocalFile, rid)
                if lf is not None:
                    task_ids = self.queue.enqueue([lf.resource_id])
                    report.repair_task_ids.extend(task_ids)
        return report

    def _check_file(self, session: Session, lf: LocalFile) -> str:
        """返回 ok / corrupt / missing。"""
        root = session.get(StorageRoot, lf.storage_root_id)
        if root is None:
            return "missing"
        try:
            path = validate_relative_path(Path(root.root_path), lf.relative_path)
            stat = path.stat()
        except (OSError, ValueError):
            lf.state = LocalFileState.MISSING.value
            session.commit()
            return "missing"

        # 快速筛查：mtime/size 未变 → 跳过（优化，不作结论）
        if lf.mtime_ns is not None and stat.st_mtime_ns == lf.mtime_ns and (
            lf.size_bytes is None or stat.st_size == lf.size_bytes
        ):
            return "ok"

        digest = hashlib.sha256()
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                digest.update(block)
        actual = digest.hexdigest()

        if lf.sha256 is not None and actual != lf.sha256:
            # 字节校验失败 → CORRUPT：隔离异常原件（不删除），标记修复
            self._quarantine(session, lf, path)
            return "corrupt"

        lf.mtime_ns = stat.st_mtime_ns
        lf.verified_at = datetime.now(UTC)
        session.commit()
        return "ok"

    def _quarantine(self, session: Session, lf: LocalFile, path: Path) -> None:
        root = session.get(StorageRoot, lf.storage_root_id)
        quarantine_name = f".corrupt-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}-{path.name}"
        quarantine_path = Path(root.root_path) / quarantine_name
        try:
            path.rename(quarantine_path)  # 原子隔离，保留异常原件
        except OSError:
            logger.exception("failed to quarantine %s", path)
            return
        lf.state = LocalFileState.QUARANTINED.value
        lf.relative_path = quarantine_name
        lf.verify_level = VerifyLevel.CORRUPT.value
        session.commit()
        logger.warning("quarantined corrupt file %s -> %s", path.name, quarantine_name)
