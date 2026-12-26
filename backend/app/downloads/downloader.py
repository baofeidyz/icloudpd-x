"""下载执行器（spec §8 下载流程）。

时序（防假成功核心）：
  claim(DOWNLOADING) → 流式写 .part + 计 SHA-256 → VERIFYING
  → verify_transfer → fsync → 原子 rename（同文件系统）→ fsync 父目录
  → DB 插入 local_file → VERIFIED

崩溃窗口与恢复（T06）：
- 流中崩溃 → .part 残留，lease 过期回收 → PENDING；恢复时清理 .part。
- rename 后、DB 前崩溃 → 孤儿已提交文件；恢复阶段识别后保留并重新走
  下载（原子 rename 同路径覆盖的是同资源未验证文件，非静默跨资源覆盖）。
- 不得仅凭路径存在认定成功。
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from backend.app.adapters.base import (
    AdapterError,
    AuthRequiredError,
    DownloadPausedError,
    DownloadURLExpiredError,
    ICloudAdapter,
    RateLimitedError,
)
from backend.app.domain.dtos import DownloadOutcome
from backend.app.domain.enums import ErrorCode, VerifyLevel
from backend.app.domain.path_policy import build_relative_path
from backend.app.downloads.verifier import TransferEvidence, verify_transfer
from backend.app.jobs.queue import TaskQueue
from backend.app.lifecycle import stopping
from backend.app.persistence.models import CloudResource, LocalFile, StorageRoot, SyncTask

logger = logging.getLogger(__name__)


@dataclass
class ExecutionResult:
    task_id: int
    final_state: str
    verify_level: VerifyLevel | None = None
    error_code: ErrorCode | None = None
    retry_after_seconds: int | None = None


class LeaseLostError(Exception):
    """下载中途 lease 失效（被回收/被新 worker 接管）：立即中止，不落盘不写库。"""


class ResourceDownloader:
    # 心跳续租间隔：默认 lease 600s，30s 续一次余量充足；
    # 续租同时持久化 bytes_downloaded（进度上报点）
    LEASE_HEARTBEAT_SECONDS = 30.0

    def __init__(
        self,
        adapter: ICloudAdapter,
        session_factory: sessionmaker[Session],
        queue: TaskQueue,
        storage_root_id: int,
        target_resolver: Callable[[CloudResource], tuple[ICloudAdapter, int]] | None = None,
        layout_prefix_resolver: Callable[[CloudResource], str] | None = None,
    ) -> None:
        self.adapter = adapter
        self.session_factory = session_factory
        self.queue = queue
        self.storage_root_id = storage_root_id
        # 多账号路由：按资源所属账号解析 (adapter, storage_root_id)；None → 单账号
        self._target_resolver = target_resolver
        # 存储布局：按资源所属图库解析子目录前缀（personal/shared/<图库名>）；None → 平铺（旧布局兼容）
        self._layout_prefix_resolver = layout_prefix_resolver
        # 暂停检查（由容器注入 sync_control.is_paused）：中断进行中的流式下载
        self._pause_check: Callable[[], bool] | None = None
        # 实时下载画像（仅内存）：task_id → {file_name, file_path, bytes_written, total_bytes}；
        # 经 /api/v1/status 暴露给 WebUI 进度面板，重启即清空（不影响正确性）
        import threading as _threading

        self._active_lock = _threading.Lock()
        self._active_downloads: dict[int, dict] = {}
        self._recent_completed: deque[dict] = deque(maxlen=8)

    def snapshot_active_downloads(self) -> list[dict]:
        with self._active_lock:
            rows = [dict(entry, task_id=tid) for tid, entry in self._active_downloads.items()]
        return sorted(rows, key=lambda r: r["task_id"])

    def snapshot_recent_completed(self) -> list[dict]:
        with self._active_lock:
            return [dict(entry) for entry in reversed(self._recent_completed)]

    def set_pause_check(self, pause_check: Callable[[], bool] | None) -> None:
        """注入暂停检查回调（容器装配时调用）：返回 True 表示应中断当前下载。"""
        self._pause_check = pause_check

    # ---------- 单任务执行 ----------

    def execute(self, task_id: int, lease_token: str) -> ExecutionResult:
        result = None
        try:
            result = self._execute(task_id, lease_token)
            return result
        finally:
            with self._active_lock:
                entry = self._active_downloads.pop(task_id, None)
            # 最近完成列表（WebUI 进度面板「已完成」区，最多 8 条）
            if entry is not None and result is not None and result.final_state == "VERIFIED":
                # 补上 task_id：活动快照是在拷贝时附加的，弹出的原始条目没有它
                # （WebUI 以 task_id 作列表 key，缺失会导致 key 重复）
                entry["task_id"] = task_id
                self._recent_completed.appendleft(entry)

    def _execute(self, task_id: int, lease_token: str) -> ExecutionResult:
        with self.session_factory() as session:
            task = session.get(SyncTask, task_id)
            resource = session.get(CloudResource, task.resource_id)
        # 多账号：按资源账号路由适配器与存储根；未装配账号回退默认（单账号兼容）
        adapter = self.adapter
        storage_root_id = self.storage_root_id
        if self._target_resolver is not None:
            adapter, storage_root_id = self._target_resolver(resource)
        with self.session_factory() as session:
            root = session.get(StorageRoot, storage_root_id)
            root_path = Path(root.root_path)
        root_path.mkdir(parents=True, exist_ok=True)

        relative = build_relative_path(resource.original_filename or "file.bin")
        prefix = ""
        if self._layout_prefix_resolver is not None:
            prefix = self._layout_prefix_resolver(resource)
            relative = f"{prefix}/{relative}" if prefix else relative
        adjusted = (
            resource.external_resource_key.endswith(":adjusted")
            and "@" in resource.external_resource_key
        )
        if not adjusted:
            relative = self._dedup_relative_path(storage_root_id, resource, relative)
        elif (
            (root_path / relative).parent.resolve() != root_path.resolve() / Path(relative).parent
            or ".." in Path(relative).parts
            or Path(relative).is_absolute()
        ):
            return self._retry(task_id, lease_token, ErrorCode.LOCAL_IO, "unsafe edit path", None)
        final_path = root_path / relative
        if prefix:
            # 子目录布局：.part 与最终文件同目录，确保原子 rename 跨同一文件系统
            final_path.parent.mkdir(parents=True, exist_ok=True)
        if adjusted:
            from backend.app.downloads.edited import is_current_edit

            # A newer edit or a restore may have taken the slot while this task waited.
            # Withdraw it before spending bandwidth on bytes that could never commit.
            with self.session_factory() as session:
                current = is_current_edit(session, resource)
            if not current:
                self.queue.mark_cancelled(
                    task_id, lease_token, ErrorCode.VERSION_UNCERTAIN, "edit superseded"
                )
                return ExecutionResult(
                    task_id, "CANCELLED", error_code=ErrorCode.VERSION_UNCERTAIN
                )
        # 上报实时进度（WebUI 进度面板数据源）：已知云端大小时可算百分比
        file_name = resource.original_filename or final_path.name
        with self._active_lock:
            self._active_downloads[task_id] = {
                "file_name": file_name,
                # 布局目录下的相对路径（目录层级 + 文件名，如 2026/12/IMG_1783.MOV）：
                # 与落盘路径一致，供 WebUI 展示；平铺布局/无拍摄时间时退化为文件名
                "file_path": f"{prefix}/{file_name}" if prefix else file_name,
                "bytes_written": 0,
                "total_bytes": resource.expected_size,
            }
        part_path = final_path.parent / f".part-{lease_token[:12]}-{final_path.name}"

        # ---- 流式下载 + 哈希 ----
        try:
            if stopping.is_set():
                self.queue.release_to_pending(task_id, lease_token)
                return ExecutionResult(task_id, "PENDING")
            instruction = adapter.build_download(
                resource.external_resource_key, resource.version_key
            )
        except RateLimitedError as exc:
            return self._retry(task_id, lease_token, ErrorCode.RATE_LIMITED, "rate limited on URL resolve", exc.retry_after_seconds)
        except AuthRequiredError as exc:
            return self._auth(task_id, lease_token, exc.message, adapter)
        except DownloadURLExpiredError:
            return self._retry(task_id, lease_token, ErrorCode.TRANSFER_FAILED, "url expired on resolve", None)
        except AdapterError as exc:
            return self._retry(task_id, lease_token, ErrorCode.TRANSFER_FAILED, exc.message, None)

        sha = hashlib.sha256()
        bytes_written = 0
        outcome: DownloadOutcome | None = None
        last_heartbeat = time.monotonic()
        try:
            def write_chunk(chunk: bytes) -> None:
                nonlocal bytes_written, last_heartbeat
                # 暂停检查（每 chunk 级）：用户点暂停后，正在下载的文件立即中断
                if self._pause_check is not None and self._pause_check():
                    raise DownloadPausedError("PAUSED", "paused by user")
                # 心跳续租（节流）：长下载（>lease 时长的大视频）不因租约过期
                # 被回收回队、再被新 worker 双写；续租失败立即中止本次执行
                now = time.monotonic()
                if now - last_heartbeat >= self.LEASE_HEARTBEAT_SECONDS:
                    if not self.queue.renew_lease(task_id, lease_token, bytes_written):
                        raise LeaseLostError(f"task {task_id}: lease lost mid-download")
                    last_heartbeat = now
                with open(part_path, "ab") as f:
                    f.write(chunk)
                sha.update(chunk)
                bytes_written += len(chunk)
                with self._active_lock:
                    entry = self._active_downloads.get(task_id)
                    if entry is not None:
                        entry["bytes_written"] = bytes_written

            if stopping.is_set():
                raise DownloadPausedError("PAUSED", "shutdown")
            outcome = adapter.stream_download(instruction, write_chunk)
        except LeaseLostError:
            _cleanup(part_path)
            logger.warning("task %s aborted: lease lost mid-download", task_id)
            return ExecutionResult(task_id, "STALE_LEASE", error_code=ErrorCode.UNKNOWN)
        except OSError as exc:
            # 磁盘满/只读卷/权限错误：暂停相关任务并告警（spec §8；T13）
            _cleanup(part_path)
            code = ErrorCode.DISK_FULL if _looks_disk_full(exc) else ErrorCode.LOCAL_IO
            logger.error("local IO error on task %s: %s", task_id, exc)
            return self._retry(task_id, lease_token, code, str(exc), None)
        except RateLimitedError as exc:
            _cleanup(part_path)
            return self._retry(task_id, lease_token, ErrorCode.RATE_LIMITED, "rate limited mid-stream", exc.retry_after_seconds)
        except DownloadPausedError:
            # 用户暂停：任务无损退回队列（不消耗重试次数），恢复同步后自动继续
            _cleanup(part_path)
            if self.queue.release_to_pending(task_id, lease_token):
                logger.info("[Storage] interrupted task=%d persisted=PENDING", task_id)
            return ExecutionResult(task_id, "PENDING", error_code=None)
        except AuthRequiredError as exc:
            _cleanup(part_path)
            return self._auth(task_id, lease_token, exc.message, adapter)
        except DownloadURLExpiredError as exc:
            _cleanup(part_path)
            # URL 过期（410/401/403/421）：先单查刷新该资源的新鲜 URL，
            # 刷新成功立即重试（retry_after=0，不消耗退避等待）；刷新失败才退避
            refreshed = False
            refresh = getattr(adapter, "refresh_download_url", None)
            if not stopping.is_set() and callable(refresh):
                try:
                    refreshed = refresh(resource.external_resource_key, resource.version_key) is not None
                except Exception:  # noqa: BLE001 —— 刷新失败退回普通重试路径
                    logger.warning("download url refresh failed for task %s", task_id, exc_info=True)
            if refreshed:
                return self._retry(
                    task_id, lease_token, ErrorCode.TRANSFER_FAILED,
                    "url refreshed after expiry; retrying immediately", 1,
                )
            return self._retry(task_id, lease_token, ErrorCode.TRANSFER_FAILED, str(exc), None)
        except AdapterError as exc:
            _cleanup(part_path)
            return self._retry(task_id, lease_token, ErrorCode.TRANSFER_FAILED, exc.message, None)

        # ---- 校验 ----
        assert outcome is not None
        # 检查点 1：流结束时 lease 已被接管 → 立即中止（不 verify 不 rename 不写 DB）
        if not self.queue.mark_verifying(task_id, lease_token, bytes_written):
            _cleanup(part_path)
            logger.warning("task %s aborted before verify: lease lost", task_id)
            return ExecutionResult(task_id, "STALE_LEASE", error_code=ErrorCode.UNKNOWN)
        evidence = TransferEvidence(sha256_hex=sha.hexdigest(), bytes_written=bytes_written, outcome=outcome)
        verdict = verify_transfer(evidence, resource.expected_size)

        if verdict.level is VerifyLevel.TRANSFER_VERIFIED:
            # 检查点 2：提交前二次校验 lease 归属（renew 顺带续租，把残窗缩到最小）
            if not self.queue.renew_lease(task_id, lease_token, bytes_written):
                _cleanup(part_path)
                logger.warning("task %s aborted before commit: lease lost", task_id)
                return ExecutionResult(task_id, "STALE_LEASE", error_code=ErrorCode.UNKNOWN)
            # ---- 原子提交：fsync → rename → fsync 目录 ----
            if adjusted:
                from backend.app.downloads.edited import EditSuperseded, commit

                try:
                    commit(
                        self.session_factory,
                        storage_root_id,
                        resource,
                        relative,
                        part_path,
                        sha.hexdigest(),
                        task_id,
                        lease_token,
                    )
                except EditSuperseded as exc:
                    _cleanup(part_path)
                    self.queue.mark_cancelled(task_id, lease_token, ErrorCode.VERSION_UNCERTAIN, str(exc))
                    return ExecutionResult(
                        task_id, "CANCELLED", error_code=ErrorCode.VERSION_UNCERTAIN
                    )
                except (ValueError, OSError) as exc:
                    _cleanup(part_path)
                    return self._retry(
                        task_id,
                        lease_token,
                        ErrorCode.VERSION_UNCERTAIN,
                        str(exc) if isinstance(exc, ValueError) else "edit publication failed",
                        None,
                    )
            else:
                from backend.app.downloads.edited import publication_lock

                # A second worker may have published this name while the stream was open.
                with publication_lock:
                    relative = self._dedup_relative_path(storage_root_id, resource, relative)
                    final_path = root_path / relative
                    _atomic_commit(part_path, final_path)
                    # DB 落库；同名竞态由 IntegrityError 兜底（确定性回退，见方法 docstring）
                    self._upsert_local_file(
                        storage_root_id,
                        resource,
                        relative,
                        final_path,
                        bytes_written,
                        verdict,
                        sha.hexdigest(),
                    )
            if self.queue.mark_verified(task_id, lease_token):
                return ExecutionResult(task_id, "VERIFIED", verify_level=verdict.level)
            # 检查点 3（残窗）：文件已提交但终态推进被拒。文件与记录均已落盘，
            # 新 worker 重下同一资源时原子 rename 同路径覆盖（T06 既有语义，安全）
            logger.warning("task %s verified but lease lost at final transition", task_id)
            return ExecutionResult(task_id, "STALE_LEASE", error_code=ErrorCode.UNKNOWN)

        # ---- 校验失败：清理 .part，按退避重试 ----
        _cleanup(part_path)
        return self._retry(
            task_id, lease_token, verdict.error_code or ErrorCode.VERIFY_FAILED, verdict.detail, None
        )

    # ---------- 失败路径 ----------

    def _upsert_local_file(
        self,
        storage_root_id: int,
        resource: CloudResource,
        relative: str,
        final_path: Path,
        bytes_written: int,
        verdict: Any,
        sha_hex: str,
    ) -> None:
        """local_file 落库（含同名提交竞态兜底）。

        `_dedup_relative_path` 是 check-then-act：检查与插入之间另一 worker 可能
        插入同路径。DB 对 (storage_root_id, relative_path) 的唯一约束是最终防线：
        捕 IntegrityError 后按 resource_key hash8 计算确定性去重路径（与下载顺序
        无关），rename 已提交文件后重插一次。同资源重下走 UPDATE 分支，不受影响。
        """
        for attempt in (0, 1):
            try:
                with self.session_factory() as session, session.begin():
                    existing = session.scalars(
                        select(LocalFile).where(
                            LocalFile.storage_root_id == storage_root_id,
                            LocalFile.relative_path == relative,
                        )
                    ).first()
                    if existing is not None:
                        # 同路径重下（原子 rename 已覆盖）：更新记录而非新增
                        existing.size_bytes = bytes_written
                        existing.sha256 = sha_hex
                        existing.verify_level = verdict.level.value
                        existing.state = "ACTIVE"
                        existing.verified_at = datetime.now(UTC)
                    else:
                        session.add(
                            LocalFile(
                                resource_id=resource.id,
                                storage_root_id=storage_root_id,
                                relative_path=relative,
                                size_bytes=bytes_written,
                                sha256=sha_hex,
                                verify_level=verdict.level.value,
                                state="ACTIVE",
                                verified_at=datetime.now(UTC),
                            )
                        )
                return
            except IntegrityError:
                if attempt == 1:
                    # 第二次仍冲突（理论不可能：同资源仅一个活动任务 + 确定性后缀）
                    raise
                dedup = _dedup_name(resource, relative)
                dedup_path = final_path.parent / PurePosixPath(dedup).name
                logger.warning(
                    "unique-path race on %s; resource %s falls back to %s",
                    relative, resource.external_resource_key, dedup,
                )
                os.replace(final_path, dedup_path)
                relative = dedup
                final_path = dedup_path

    def _dedup_relative_path(
        self, storage_root_id: int, resource: CloudResource, relative: str
    ) -> str:
        """跨资源同名去重：同路径已被【不同资源】占用时，确定性追加 -<hash8>。

        - 同资源重下：路径不变（原子 rename 覆盖，既有语义）；
        - 不同资源同名（如两台设备的 IMG_1234.HEIC）：hash 取自 resource_key，
          确定性且与下载顺序无关；先到者保留干净文件名，后到者带后缀落盘。
        DB 对 (storage_root_id, relative_path) 有唯一约束，此检查防止 IntegrityError；
        检查与插入之间的竞态由 _upsert_local_file 的 IntegrityError 兜底。
        """
        with self.session_factory() as session:
            clash = session.scalars(
                select(LocalFile).where(
                    LocalFile.storage_root_id == storage_root_id,
                    LocalFile.relative_path == relative,
                )
            ).first()
        if clash is None or clash.resource_id == resource.id:
            return relative
        dedup = _dedup_name(resource, relative)
        logger.info(
            "filename collision on %s; resource %s falls back to %s",
            relative, resource.external_resource_key, dedup,
        )
        return dedup

    def _retry(
        self, task_id: int, lease_token: str, code: ErrorCode, message: str,
        retry_after: int | None,
    ) -> ExecutionResult:
        if stopping.is_set():
            self.queue.release_to_pending(task_id, lease_token)
            return ExecutionResult(task_id, "PENDING")
        self.queue.mark_retry_wait(task_id, lease_token, code, message, retry_after)
        return ExecutionResult(task_id, "RETRY_WAIT", error_code=code, retry_after_seconds=retry_after)

    def _auth(
        self, task_id: int, lease_token: str, message: str, adapter: ICloudAdapter
    ) -> ExecutionResult:
        if stopping.is_set():
            self.queue.release_to_pending(task_id, lease_token)
            return ExecutionResult(task_id, "PENDING")
        # adapter 初始化中（后台会话恢复未完成）属瞬时态：短退避重试，
        # 不标 AUTH_REQUIRED——单个僵尸标记会冻结其所属账号的任务认领。
        # 必须用【按资源路由后】的 adapter 判断（多账号隔离，审计主题 B3）：
        # 主账号 CONNECTING 与其他账号的认证失效互不相干。
        state = getattr(adapter, "auth_state", lambda: "")()
        if state == "CONNECTING":
            return self._retry(
                task_id, lease_token, ErrorCode.AUTH_REQUIRED,
                f"adapter still connecting; {message}", 5,
            )
        self.queue.mark_auth_required(task_id, lease_token, message)
        return ExecutionResult(task_id, "AUTH_REQUIRED", error_code=ErrorCode.AUTH_REQUIRED)


# ---------- 崩溃恢复（T06） ----------


def _dedup_name(resource: CloudResource, relative: str) -> str:
    """确定性去重路径：-<hash8(resource_key)> 后缀，与下载顺序无关。"""
    path = PurePosixPath(relative)
    tag = hashlib.sha256(resource.external_resource_key.encode()).hexdigest()[:8]
    dedup_name = f"{path.stem}-{tag}{path.suffix}"
    return str(path.with_name(dedup_name))


def recover_verified(factory, queue):
    """Close the crash window between committing LocalFile and marking its task."""
    from backend.app.domain.path_policy import validate_relative_path
    from backend.app.downloads.scrub import _changed, _sha256_of_file

    with factory() as session:
        candidates = session.execute(
            select(SyncTask, LocalFile, StorageRoot, CloudResource.expected_size)
            .join(LocalFile, LocalFile.resource_id == SyncTask.resource_id)
            .join(StorageRoot, StorageRoot.id == LocalFile.storage_root_id)
            .join(CloudResource, CloudResource.id == SyncTask.resource_id)
            .where(SyncTask.state == "VERIFYING", SyncTask.lease_token.is_not(None),
                   LocalFile.state == "ACTIVE", LocalFile.verify_level == "TRANSFER_VERIFIED",
                   LocalFile.sha256.is_not(None))
        ).all()
    for task, local, root, expected in candidates:
        if stopping.is_set():
            return
        try:
            base = Path(root.root_path).resolve()
            path = validate_relative_path(base, local.relative_path)
            if path != base / local.relative_path or not path.is_file():
                continue
            stat = path.stat()
            if stat.st_size != local.size_bytes or expected not in (None, stat.st_size):
                continue
            if _sha256_of_file(path) == local.sha256 and not _changed(path, stat):
                queue.mark_verified(task.id, task.lease_token)
        except (OSError, ValueError):
            logger.warning("[Storage] cannot validate interrupted task=%d", task.id)


def recover_orphans(session_factory: sessionmaker[Session], storage_root_id: int) -> dict[str, int]:
    """识别 .part 残留与孤儿已提交文件（os.walk 全树，覆盖子目录布局）。

    - 仅清理匹配下载器命名且不在 local_file 的临时文件。
    - 已提交但无 local_file 记录的文件：保留（rename 安全覆盖），记录计数。
      判定键为相对存储根的 POSIX 路径（与 DB relative_path 一致）。
      隔离文件 .corrupt-* 的路径在隔离时已更新入 DB，不会误计。
    不得仅凭文件存在认定成功。
    """
    stats = {"part_removed": 0, "orphan_committed": 0}
    with session_factory() as session:
        root = session.get(StorageRoot, storage_root_id)
        if root is None:
            return stats  # 存储根未配置：无可恢复内容
        root_path = Path(root.root_path)
        known_relative = set(
            session.scalars(
                select(LocalFile.relative_path).where(
                    LocalFile.storage_root_id == storage_root_id
                )
            ).all()
        )

    if not root_path.exists():
        return stats
    for dirpath, _dirnames, filenames in os.walk(root_path):
        if stopping.is_set():
            break
        for name in filenames:
            entry = Path(dirpath) / name
            rel = entry.relative_to(root_path).as_posix()
            if rel not in known_relative and re.fullmatch(r"\.part-[0-9a-f]{3,12}-.+", name):
                _cleanup(entry)
                stats["part_removed"] += 1
                continue
            if rel not in known_relative:
                stats["orphan_committed"] += 1  # 保留；重新下载时原子覆盖
    return stats


# ---------- 辅助 ----------


def _cleanup(part_path: Path) -> None:
    try:
        part_path.unlink(missing_ok=True)
    except OSError:
        logger.warning("failed to clean part file %s", part_path)


def _looks_disk_full(exc: OSError) -> bool:
    import errno

    return exc.errno in (errno.ENOSPC, errno.EDQUOT)


def _atomic_commit(part_path: Path, final_path: Path) -> None:
    """flush/fsync → rename → fsync 父目录（spec §8）。"""
    with open(part_path, "rb+") as f:
        f.flush()
        os.fsync(f.fileno())
    os.replace(part_path, final_path)  # 同文件系统原子提交
    dir_fd = os.open(final_path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
