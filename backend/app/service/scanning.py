"""扫描编排域：范围/布局配置、扫描触发、范围外标记、扫描进度与环形日志。"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import func, select, update

from backend.app.adapters.base import AuthRequiredError
from backend.app.domain.backup_scope import (
    parse_scope_config,
    scope_setting_key,
    scope_targets,
)
from backend.app.domain.enums import SyncTaskState
from backend.app.domain.storage_layout import (
    SHARED_ZONE_PREFIX,
    layout_setting_key,
    parse_layout_config,
    structure_prefix,
)
from backend.app.lifecycle import stopping
from backend.app.persistence.models import (
    CloudResource,
    Library,
    LocalFile,
    ScanAssetResource,
    ScanRun,
    Setting,
    StorageRoot,
    SyncTask,
)
from backend.app.persistence.repos import get_or_create_library
from backend.app.service.runtime import AccountRuntime

# 备份目录占用快照（settings 表 KV，key = disk_usage:<storage_root_id>）：上次扫描本地
# 索引时量出的目录实际占用（总量 / 属于当前图库的部分），供仪表盘展示
DISK_USAGE_SETTING_PREFIX = "disk_usage:"

if TYPE_CHECKING:
    from backend.app.domain.backup_scope import ScanTarget

logger = logging.getLogger(__name__)


class BaselineRequired(Exception):
    pass


class ScanningMixin:
    def edited_policy(self, account_id):
        """See downloads.edited.effective_policy: the checkbox decides unless a row says otherwise."""
        from backend.app.downloads.edited import effective_policy

        with self.session_factory() as session:
            return effective_policy(session, account_id)

    @staticmethod
    def _fallback_key(library_id: int) -> str:
        return f"delta_fallback:{library_id}"

    def _note_fallback(self, library_id: int, reason: str, kind: str = "unreadable") -> None:
        """Remember why a library needed a full scan, so the interface can say so."""
        key = self._fallback_key(library_id)
        with self.session_factory() as session, session.begin():
            row = session.get(Setting, key)
            count = json.loads(row.value)["count"] if row and row.value else 0
            value = json.dumps(
                {
                    "reason": reason,
                    "kind": kind,
                    "count": count + 1,
                    "at": datetime.now(UTC).isoformat(),
                }
            )
            if row is None:
                session.add(Setting(key=key, value=value))
            else:
                row.value = value

    def _clear_fallback(self, library_id: int) -> None:
        with self.session_factory() as session, session.begin():
            if (row := session.get(Setting, self._fallback_key(library_id))) is not None:
                session.delete(row)

    def checkpoint_status(self):
        """Per library: the checkpoint if there is one, and why the last one failed if not.

        A library whose baseline never got established has no cursor row, and that
        is exactly when the reason for falling back needs to reach the user.
        """
        from backend.app.persistence.models import LibraryCursor

        with self.session_factory() as s:
            rows = []
            for lib, c in s.execute(
                select(Library, LibraryCursor).outerjoin(
                    LibraryCursor, LibraryCursor.library_id == Library.id
                )
            ):
                note = s.get(Setting, self._fallback_key(lib.id))
                fallback = json.loads(note.value) if note and note.value else None
                if c is None and fallback is None:
                    continue  # nothing was ever attempted for this library
                rows.append(
                    dict(
                        account_id=lib.account_id,
                        library=lib.external_library_id,
                        checked_at=c.checked_at.isoformat() if c else None,
                        full_at=c.full_at.isoformat() if c else None,
                        mode=c.mode if c else None,
                        changes=c.changes if c else 0,
                        run_id=c.run_id if c else None,
                        fallback=fallback,
                    )
                )
            return rows

    def resume_interrupted_scans(self):
        """Repeat only a latest interrupted inventory. Never infer download consent."""
        import threading

        with self.session_factory() as session:
            latest = select(func.max(ScanRun.id)).group_by(ScanRun.library_id)
            accounts = session.scalars(
                select(Library.account_id).join(ScanRun)
                .where(ScanRun.id.in_(latest), ScanRun.error_code == "INTERRUPTED")
                .distinct()
            ).all()

        def resume():
            for aid in accounts:
                runtime = self.account_runtimes.get(aid)
                if stopping.is_set() or self.sync_control.is_paused():
                    return
                if runtime and (runtime.adapter or self.adapter).auth_state() == "AUTHENTICATED":
                    logger.info("[Storage] resuming interrupted inventory account=%d", aid)
                    self.start_scan(account_id=aid)

        if accounts:
            threading.Thread(target=resume, name="resume-scan", daemon=True).start()

    def start_scan(
        self, confirmation: bool = False, account_id: int | None = None, mode: str = "full"
    ) -> dict[int, int] | None:
        """禁止并发扫描（全局锁）；返回 {account_id: scan_run_id} 或 None（已有扫描进行中）。

        account_id=None → 扫描全部已装配账号（多账号语义）；单账号部署等价旧签名。
        兼容注意：旧调用方期望单 run_id；新返回 dict。API 层负责形态适配。
        """
        if stopping.is_set():
            return None
        acquired = self._scan_lock.acquire(blocking=False)
        if not acquired:
            return None
        try:
            # 本次扫描的目录占用累计（按存储根）；每个目标索引完即落盘
            self._disk_totals = {}
            targets: list[AccountRuntime]
            if account_id is not None:
                runtime = self.account_runtimes.get(account_id)
                targets = [runtime] if runtime else []
            else:
                targets = [self.account_runtimes[a] for a in self.account_order]
            results: dict[str, int] = {}
            from backend.app.adapters.icloud.vendor_gateway import RebuildRequired
            from backend.app.inventory.incremental import Checkpoint
            from backend.app.inventory.scanner import InventoryScanner

            full_scan = False
            for runtime in targets:
                adapter = runtime.adapter or self.adapter
                scanner = self.scanner if adapter is self.adapter else InventoryScanner(adapter)
                edits = self.edited_policy(runtime.account_id)
                complete_only = True
                from backend.app.inventory.incremental import prune_cursor_secrets

                prune_cursor_secrets(self.session_factory, getattr(adapter, "cursor_store", None))
                scan_targets = self.selected_scopes(runtime.account_id)
                for target in scan_targets:
                    if stopping.is_set():
                        return None
                    with self.session_factory() as session, session.begin():
                        library=get_or_create_library(
                            session, runtime.account_id, target.external_library_id, target.scope
                        )
                    pointers = runtime.run_pointers(target.external_library_id)
                    scan_summary: dict = {}
                    checkpoint = None
                    previous = pointers["last_scan_run_id"]
                    run_id = None
                    if (
                        len(target.routes) == 1
                        and not target.routes[0].startswith("album:")
                        and callable(getattr(adapter, "zone_checkpoint", None))
                    ):
                        try:
                            adapter.set_scan_account(runtime.account_id)
                            checkpoint = Checkpoint(self, adapter, library, target, edits)
                            # Roll out automatic deltas per library after comparing with full scans.
                            allowed = os.getenv("ICLOUDPD_AUTO_DELTA", "").split(",")
                            key = f"{runtime.account_id}:{target.external_library_id}"
                            use_delta = mode == "incremental" or (
                                mode == "auto" and ("*" in allowed or key in allowed)
                            )
                            if not confirmation and use_delta:
                                run_id = checkpoint.apply(previous)
                        except RebuildRequired as exc:
                            logger.warning("incomplete delta, rebuilding library %s: %s", library.id, exc)
                            self._note_fallback(library.id, str(exc), exc.kind)
                        except (KeyError, ValueError, TypeError) as exc:
                            logger.warning(
                                "incomplete delta, rebuilding library %s: %s",
                                library.id, type(exc).__name__,
                            )
                            self._note_fallback(library.id, f"unreadable change response ({type(exc).__name__})")
                        except AuthRequiredError:
                            # The checkpoint is intact and resumes after login. Only an explicit
                            # incremental request reports it; automatic mode records a normal
                            # AUTH_REQUIRED scan instead of a missing baseline.
                            if mode == "incremental" and not confirmation:
                                raise
                            logger.warning("delta needs authentication for library %s", library.id)
                        except Exception as exc:
                            # The error code is a fixed label; messages may quote the response.
                            logger.warning(
                                "checkpoint unavailable: %s %s",
                                type(exc).__name__, getattr(exc, "code", "") or "",
                            )
                            if checkpoint and use_delta and not confirmation:
                                raise BaselineRequired from None
                    if run_id is not None:
                        complete_only = False
                        self._clear_fallback(library.id)
                        if previous != run_id:
                            from backend.app.downloads.edited import cancel_superseded_edits

                            # A new projection withdraws the confirmation: completeness is
                            # only claimed from a full enumeration of the same manifest.
                            pointers["confirmation_run_id"] = None
                            cancel_superseded_edits(self.session_factory, library.id)
                        pointers["last_scan_run_id"] = run_id
                        results[f"{runtime.account_id}:{target.external_library_id}"] = run_id
                        self.hub.publish(
                            "delta",
                            {
                                "account_id": runtime.account_id,
                                "scan_run_id": run_id,
                                "changed": previous != run_id,
                            },
                        )
                        continue
                    if not confirmation and mode == "incremental":
                        raise BaselineRequired
                    full_scan = True
                    run_id = scanner.run(
                        edit_policy=edits,
                        session_factory=self.session_factory,
                        account_id=runtime.account_id,
                        external_library_id=target.external_library_id,
                        previous_run_id=pointers["last_scan_run_id"],
                        on_progress=self._scan_progress_callback(
                            runtime, target.external_library_id
                        ),
                        routes=target.routes,
                        summary_out=scan_summary,
                    )
                    if stopping.is_set():
                        return None
                    with self.session_factory() as session:
                        finished = session.get(ScanRun, run_id)
                        prior = session.get(ScanRun, previous) if previous else None
                    if (
                        checkpoint
                        and finished.state == "COMPLETE"
                        and (not confirmation or (prior and prior.coverage_state == "INCREMENTAL"))
                    ):
                        # Replay changes since T0 before publishing the checkpoint.
                        try:
                            run_id = checkpoint.baseline(run_id)
                            self._clear_fallback(library.id)
                        except RebuildRequired as exc:
                            # A partial response must never advance beyond T0.
                            logger.warning("delta catch-up incomplete; next scan will rebuild: %s", exc)
                            self._note_fallback(
                                library.id, f"changes during the full scan: {exc}", exc.kind
                            )
                            checkpoint = None
                        except Exception as exc:
                            logger.warning("checkpoint storage failed: %s", type(exc).__name__)
                            self._note_fallback(
                                library.id,
                                f"changes during the full scan could not be read: {type(exc).__name__}",
                            )
                    if confirmation and prior and prior.coverage_state == "INCREMENTAL":
                        pointers["last_scan_run_id"] = run_id
                        # The full enumeration is itself the confirmation unless changes
                        # landed while it ran; those stay unconfirmed until a quiet pass.
                        pointers["confirmation_run_id"] = (
                            run_id if finished.id == run_id else None
                        )
                    elif confirmation:
                        pointers["confirmation_run_id"] = run_id
                    else:
                        pointers["last_scan_run_id"] = run_id
                        pointers["confirmation_run_id"] = None
                    results[f"{runtime.account_id}:{target.external_library_id}"] = run_id
                    # 本地索引：把备份目录中已有的文件按（名+大小）匹配本 run 资源集，
                    # 写 SIZE_MATCH 行（不计完成度，由「重新校验」升级）。范围限定本
                    # run 资源集合，不会被随后的 _mark_out_of_scope 标记。
                    if finished.state != "COMPLETE" or finished.id != run_id:
                        complete_only = False
                    local_counts = (
                        self._index_local_files(runtime, target, run_id)
                        if finished.state == "COMPLETE" and finished.id == run_id
                        else None
                    )
                    self._save_disk_totals()
                    # 发布扫描终态事件（SSE + Telegram 共享）：结构化字段供双端
                    # 各自做本地化摘要（新增项数/预计占用由成员表对历史成功扫描求差）
                    with self.session_factory() as session:

                        run = session.get(ScanRun, run_id)
                        if run is not None:
                            new_count, new_bytes = self._new_asset_stats(session, run_id)
                            duration = None
                            if run.started_at is not None and run.finished_at is not None:
                                duration = max(
                                    0, int((run.finished_at - run.started_at).total_seconds())
                                )
                            self.hub.publish("scan", {
                                "account_id": runtime.account_id,
                                "display_name": runtime.display_name,
                                "library": target.external_library_id,
                                "scan_run_id": run_id,
                                "state": run.state,
                                "coverage": run.coverage_state,
                                "confirmation": confirmation,
                                "pages_done": run.page_count,
                                "observed_unique": run.observed_unique_count,
                                "expected_total": run.expected_asset_count,
                                "duplicate_count": run.duplicate_count,
                                "problem_count": scan_summary.get("problem_count", 0),
                                "problems": scan_summary.get("problems", []),
                                "new_assets": new_count,
                                "new_assets_bytes": new_bytes,
                                "duration_seconds": duration,
                                "manifest_digest": run.manifest_digest,
                                "error_code": run.error_code,
                                "local_indexed": local_counts.indexed if local_counts else 0,
                                "local_unmatched": local_counts.unmatched if local_counts else 0,
                            })

                    # 注意：扫描到此为止——只产出不可变清单，绝不自动生成同步计划/入队。
                    # 下载必须显式调用 start_sync（WebUI「开始备份」或 POST /api/v1/sync/start）。
                # 范围外标记：不在最新目标集里的本地文件标记 OUT_OF_SCOPE（文件保留，绝不删除）
                if complete_only and not stopping.is_set():
                    self._mark_out_of_scope(runtime)
            # 本地索引命中的文件默认后台自动哈希核验（无需手动点「重新校验」）
            if full_scan and not stopping.is_set():
                self.start_background_verification()
                # 主账号/主库读取方经派生 property 直取指针（单源，无镜像写）
            return results
        finally:
            self._scan_lock.release()

    def scan_in_progress(self) -> bool:
        return self._scan_lock.locked()

    @staticmethod
    def _new_asset_stats(session, run_id: int) -> tuple[int, int]:
        """本次扫描相对全部历史成功扫描的新增资产数与预计占用字节。

        新增 = 出现在本运行成员表、且从未出现在任何更早的 COMPLETE 运行中的
        asset（失败/不完整扫描不作为基线，避免把中断扫描的半拉子清单当历史）。
        预计占用 = 这些 asset 的 required 资源的 expected_size 之和（可选预览级
        版本不计入——它们不参与「已验证备份」结论，下载亦受 photo_size 配置约束）。
        """
        from sqlalchemy import func, select

        from backend.app.domain.enums import ScanState
        from backend.app.persistence.models import (
            CloudResource,
            ScanAsset,
            ScanAssetResource,
            ScanRun,
        )

        prior = (
            select(ScanAsset.asset_id)
            .join(ScanRun, ScanRun.id == ScanAsset.scan_id)
            .where(ScanRun.id < run_id, ScanRun.state == ScanState.COMPLETE.value)
            .scalar_subquery()
        )
        count = session.scalar(
            select(func.count())
            .select_from(ScanAsset)
            .where(ScanAsset.scan_id == run_id, ScanAsset.asset_id.not_in(prior))
        )
        new_ids = (
            select(ScanAsset.asset_id)
            .where(ScanAsset.scan_id == run_id, ScanAsset.asset_id.not_in(prior))
            .scalar_subquery()
        )
        total_bytes = session.scalar(
            select(func.coalesce(func.sum(CloudResource.expected_size), 0))
            .select_from(ScanAssetResource)
            .join(CloudResource, CloudResource.id == ScanAssetResource.resource_id)
            .where(
                ScanAssetResource.scan_id == run_id,
                ScanAssetResource.required.is_(True),
                ScanAssetResource.asset_id.in_(new_ids),
            )
        )
        return int(count or 0), int(total_bytes or 0)

    # ---------- 备份范围 ----------

    def get_scope_config(self, account_id: int) -> dict:
        """读取账号范围配置（未配置/损坏 → 默认全量个人图库，诚实降级）。"""


        with self.session_factory() as session:
            row = session.get(Setting, scope_setting_key(account_id))
            if row is None:
                return parse_scope_config(None)
            try:
                raw = json.loads(row.value)
            except (TypeError, ValueError):
                return parse_scope_config(None)
            return parse_scope_config(raw)

    def set_scope_config(self, account_id: int, config: object) -> dict:
        """保存账号范围配置（规范化后落库；生效需重新扫描）。"""

        normalized = parse_scope_config(config)
        with self.session_factory() as session, session.begin():
            key = scope_setting_key(account_id)
            row = session.get(Setting, key)
            if row is None:
                row = Setting(key=key, value=json.dumps(normalized))
                session.add(row)
            else:
                row.value = json.dumps(normalized)
        return normalized

    def selected_scopes(self, account_id: int) -> list[ScanTarget]:
        """账号当前选中的扫描目标（默认全量个人图库，行为与旧版一致）。"""

        return scope_targets(self.get_scope_config(account_id))

    def last_scoped_scan_run_id(self, account_id: int | None = None) -> int | None:
        """范围内库的最新一次扫描 run id（仪表盘「最近一次扫描」数据源）。

        只看当前范围内库的指针：范围外库的旧失败（如主库 AUTH_REQUIRED，
        用户后来把主库移出范围）不该继续顶在仪表盘上打扰用户。
        """
        order = self.account_order
        aid = account_id if account_id is not None else (order[0] if order else None)
        runtime = self.account_runtimes.get(aid) if aid is not None else None
        if runtime is None:
            return None
        run_ids = [
            pointer["last_scan_run_id"]
            for target in self.selected_scopes(runtime.account_id)
            if (pointer := runtime.run_pointers(target.external_library_id))["last_scan_run_id"] is not None
        ]
        return max(run_ids) if run_ids else None

    def cancel_out_of_scope_tasks(self, account_id: int) -> int:
        """范围变更后调用：把目标集之外库的遗留任务取消（PENDING/RETRY_WAIT/AUTH_REQUIRED/FAILED → CANCELLED）。

        不取消的话，旧范围时代入队的任务会被 worker 照常下载（范围外资源
        继续落盘，与用户意图矛盾）。相簿级裁剪不在此处理（任务粒度是库/资源，
        相簿裁剪由扫描目标 routes 控制）。DOWNLOADING 中的任务不取消，自然终态。
        """


        target_ids = {t.external_library_id for t in self.selected_scopes(account_id)}
        with self.session_factory() as session, session.begin():
            stale_ids = session.scalars(
                select(SyncTask.id)
                .join(CloudResource, CloudResource.id == SyncTask.resource_id)
                .join(Library, Library.id == CloudResource.library_id)
                .where(
                    Library.account_id == account_id,
                    SyncTask.state.in_(
                        [
                            SyncTaskState.PENDING.value,
                            SyncTaskState.RETRY_WAIT.value,
                            SyncTaskState.AUTH_REQUIRED.value,
                            SyncTaskState.FAILED.value,
                        ]
                    ),
                )
            ).all()
            if not stale_ids:
                return 0
            # 逐个过滤目标集（库不在目标集 → 取消）
            lib_of = dict(
                session.execute(
                    select(SyncTask.id, Library.external_library_id)
                    .join(CloudResource, CloudResource.id == SyncTask.resource_id)
                    .join(Library, Library.id == CloudResource.library_id)
                    .where(SyncTask.id.in_(stale_ids))
                ).all()
            )
            to_cancel = [tid for tid in stale_ids if lib_of.get(tid) not in target_ids]
            if not to_cancel:
                return 0
            result = session.execute(
                update(SyncTask)
                .where(SyncTask.id.in_(to_cancel))
                .values(state=SyncTaskState.CANCELLED.value, next_attempt_at=None)
            )
            return result.rowcount or 0

    def cancel_pending_tasks(self, account_id: int) -> int:
        """配置变更后调用：清空该账号整个下载计划（→ CANCELLED）。

        配置（范围/目录）变更后旧计划不再逐条判定，直接整体清空，
        由重新扫描 + 开始同步按新配置重建。 DOWNLOADING/VERIFYING 不打断
        （自然终态）；VERIFIED 不动（已落盘文件不受影响）。
        CANCELLED 非活动状态（不在部分唯一索引内），重建计划不受阻碍。
        """


        with self.session_factory() as session, session.begin():
            result = session.execute(
                update(SyncTask)
                .where(
                    SyncTask.state.in_(
                        [
                            SyncTaskState.PENDING.value,
                            SyncTaskState.RETRY_WAIT.value,
                            SyncTaskState.AUTH_REQUIRED.value,
                            SyncTaskState.FAILED.value,
                        ]
                    ),
                    SyncTask.resource_id.in_(
                        select(CloudResource.id)
                        .join(Library, Library.id == CloudResource.library_id)
                        .where(Library.account_id == account_id)
                    ),
                )
                .values(state=SyncTaskState.CANCELLED.value, next_attempt_at=None)
            )
            return result.rowcount or 0

    def _account_root_path(self, account_id: int) -> str:
        """账号存储根的绝对路径（首个账号 = 全局根，后续账号 = 根/account-<id>）。"""

        runtime = self.account_runtimes.get(account_id)
        root_id = runtime.storage_root_id if runtime is not None else self.storage_root_id
        with self.session_factory() as session:
            row = session.get(StorageRoot, root_id)
            return row.root_path if row is not None else self.storage_root_path

    def get_layout_config(self, account_id: int) -> dict:
        """账号存储布局（personal/shared 目录的绝对路径 + 各自 StorageRoot id）。"""

        account_root = self._account_root_path(account_id)
        try:
            with self.session_factory() as session:
                row = session.get(Setting, layout_setting_key(account_id))
                if row is None:
                    layout = parse_layout_config(None, root_path=account_root)
                else:
                    layout = parse_layout_config(json.loads(row.value), root_path=account_root)
        except (TypeError, ValueError):
            layout = parse_layout_config(None, root_path=account_root)
        layout["personal_root_id"] = self._ensure_storage_root(layout["personal_dir"])
        layout["shared_root_id"] = self._ensure_storage_root(layout["shared_dir"])
        return layout

    def _ensure_storage_root(self, abs_path: str) -> int:
        """按绝对路径取 StorageRoot 行 id，不存在则建（幂等）。"""


        with self.session_factory() as session, session.begin():
            row = session.scalars(
                select(StorageRoot).where(StorageRoot.root_path == abs_path)
            ).first()
            if row is not None:
                return row.id
            row = StorageRoot(label=f"layout:{abs_path}", root_path=abs_path, writable=True)
            session.add(row)
            session.flush()
            return row.id

    def set_layout_config(self, account_id: int, config: object) -> dict:
        """保存账号存储布局（存量文件不动，新下载按新布局）。"""

        normalized = parse_layout_config(config, root_path=self._account_root_path(account_id))
        with self.session_factory() as session, session.begin():
            key = layout_setting_key(account_id)
            row = session.get(Setting, key)
            if row is None:
                row = Setting(key=key, value=json.dumps(normalized))
                session.add(row)
            else:
                row.value = json.dumps(normalized)
        normalized["personal_root_id"] = self._ensure_storage_root(normalized["personal_dir"])
        normalized["shared_root_id"] = self._ensure_storage_root(normalized["shared_dir"])
        return normalized

    def _download_relative_prefix(self, resource) -> str:
        """下载器回调：资源在布局目录下的相对子目录前缀。

        目录即最终目录：共享图库不再追加 <图库名> 子目录，选定的目录就是
        落盘目录；dir_structure = year_month 时按资产拍摄时间追加 YYYY/MM。
        拍摄时间缺失时诚实回退无前缀（不按下载时间猜测）。
        """

        with self.session_factory() as session:
            library = session.get(Library, resource.library_id)
        if library is None:
            return ""
        layout = self.get_layout_config(library.account_id)
        metadata = None
        if resource.metadata_json:
            try:
                metadata = json.loads(resource.metadata_json)
            except (TypeError, ValueError):
                metadata = None
        # 目录时间换算显式时区（审计遗留修复，见 core._dir_timezone）
        return structure_prefix(layout, metadata, tz=self._dir_timezone())

    def _library_storage_root(self, resource) -> int | None:
        """按资源所属图库解析布局存储根（personal/shared 各自独立目录）。"""

        with self.session_factory() as session:
            library = session.get(Library, resource.library_id)
        if library is None:
            return None
        external = library.external_library_id
        aid = library.account_id
        if external.startswith("shared-lib:") or external.startswith(SHARED_ZONE_PREFIX):
            key = "shared_root_id"
        else:
            key = "personal_root_id"
        try:
            return int(self.get_layout_config(aid).get(key))
        except (TypeError, ValueError):
            return None

    def _index_local_files(self, runtime: AccountRuntime, target, run_id: int):
        """扫描后本地索引：备份目录已有文件 → SIZE_MATCH 行（返回 None = 不可索引）。

        布局根解析与 _library_storage_root 同模式（shared-lib:/SharedSync- 前缀
        → shared_root_id，否则 personal_root_id）；目录不存在或本 run 无可匹配
        资源时静默跳过（零计数），不阻塞扫描主流程。
        """
        from backend.app.inventory.local_indexer import (
            DiskTotals,
            LocalIndexCounts,
            build_resource_index,
            index_storage_root,
        )

        external = target.external_library_id
        if external.startswith("shared-lib:") or external.startswith(SHARED_ZONE_PREFIX):
            key = "shared_root_id"
        else:
            key = "personal_root_id"
        try:
            root_id = int(self.get_layout_config(runtime.account_id).get(key))
        except (TypeError, ValueError):
            return None
        with self.session_factory() as session:
            root = session.get(StorageRoot, root_id)
            if root is None or not Path(root.root_path).is_dir():
                return None
        with self.session_factory() as session:
            resource_index = build_resource_index(session, run_id)
        if not resource_index:
            return LocalIndexCounts()
        # 目录占用按存储根累计：同一目录被多个图库目标遍历时，图库内文件取并集
        totals = self._disk_totals.setdefault(root_id, DiskTotals())
        if runtime.account_id not in totals.account_ids:
            totals.account_ids.append(runtime.account_id)
        return index_storage_root(
            self.session_factory,
            storage_root_id=root_id,
            resource_index=resource_index,
            on_progress=self._scan_progress_callback(runtime, external),
            disk=totals,
        )

    def _save_disk_totals(self) -> None:
        """把本次扫描累计的目录占用快照落盘（每个存储根一条 KV）。"""
        for root_id, totals in self._disk_totals.items():
            if not totals.walked:
                continue  # 该根本次扫描没有被遍历（目录不存在 / 本 run 无可匹配资源）
            payload = {
                **totals.snapshot(),
                "storage_root_id": root_id,
                "account_ids": totals.account_ids,
                "scanned_at": datetime.now(UTC).isoformat(),
            }
            try:
                with self.session_factory() as session, session.begin():
                    key = f"{DISK_USAGE_SETTING_PREFIX}{root_id}"
                    row = session.get(Setting, key)
                    if row is None:
                        session.add(Setting(key=key, value=json.dumps(payload)))
                    else:
                        row.value = json.dumps(payload)
            except Exception:  # noqa: BLE001 —— 占用统计是旁路，不拖垮扫描主流程
                logger.warning("disk usage snapshot not saved for root %s", root_id, exc_info=True)

    def disk_usage_snapshot(self) -> list[dict]:
        """各存储根的目录占用快照（上次扫描本地索引时），供 /api/v1/status。"""
        out: list[dict] = []
        try:
            with self.session_factory() as session:
                rows = session.scalars(
                    select(Setting).where(Setting.key.like(f"{DISK_USAGE_SETTING_PREFIX}%"))
                ).all()
                for row in rows:
                    try:
                        data = json.loads(row.value)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(data, dict):
                        out.append(data)
        except Exception:  # noqa: BLE001 —— 读取失败不拖垮状态接口
            logger.warning("disk usage snapshot unavailable", exc_info=True)
        return sorted(out, key=lambda d: d.get("storage_root_id", 0))

    def _mark_out_of_scope(self, runtime: AccountRuntime) -> None:
        """范围外标记：不在最新目标集里的本地文件标记 OUT_OF_SCOPE。

        目标集 = 选中范围内各库最新一次运行的 ScanAssetResource 并集。
        相簿模式下取消的相簿仍在同一库行内，因此必须按运行目标集判定，
        而不是按库判定。只改清单状态，文件保留在磁盘（绝不删除）；
        Evaluator 只统计 state=ACTIVE，范围外文件自然退出分母。
        """


        account_id = runtime.account_id
        # 目标集以「扫描运行 ID 列表（个位数）驱动的服务端子查询」表达，
        # 不把 potentially 数万级的 resource_id 集合展开为绑定参数（SQLite 上限 32766）
        scope_scan_ids: list[int] = [
            pointers["last_scan_run_id"]
            for pointers in runtime.library_runs.values()
            if pointers["last_scan_run_id"] is not None
        ]
        with self.session_factory() as session, session.begin():
            account_resource_ids = (
                select(CloudResource.id)
                .join(Library, Library.id == CloudResource.library_id)
                .where(Library.account_id == account_id)
            )
            query = update(LocalFile).where(
                LocalFile.state == "ACTIVE",
                LocalFile.resource_id.in_(account_resource_ids),
            )
            if scope_scan_ids:
                in_scope = select(ScanAssetResource.resource_id).where(
                    ScanAssetResource.scan_id.in_(scope_scan_ids)
                )
                query = query.where(LocalFile.resource_id.not_in(in_scope))
            result = session.execute(query.values(state="OUT_OF_SCOPE"))
        if result.rowcount:
            logger.info(
                "out-of-scope marked: account=%s files=%s", account_id, result.rowcount
            )

    # ---------- 扫描实时进度 ----------

    def _scan_progress_callback(self, runtime: AccountRuntime, external_library_id: str):
        """扫描器逐页进度回调：更新注册表 + 追加环形日志 + 发布 SSE 事件。

        回调在扫描线程同步执行；进度数据结构化（无 Apple ID/凭据），可安全外发。
        终态进度保留在注册表中（直到该账号下次扫描覆盖），供 WebUI 展示结果摘要。
        """

        def cb(info: dict) -> None:
            entry = {
                "account_id": runtime.account_id,
                "display_name": runtime.display_name,
                "library": external_library_id,
                **info,
            }
            message = _scan_log_message(entry)
            with self._scan_progress_lock:
                self._scan_progress[runtime.account_id] = entry
                self._scan_log_seq += 1
                log_entry = {
                    "seq": self._scan_log_seq,
                    "time": datetime.now(UTC).isoformat(),
                    "account_id": runtime.account_id,
                    "display_name": runtime.display_name,
                    "message": message,
                    **info,
                }
                self._scan_logs.append(log_entry)
            # seq 落 KV（跨重启单调，锁外执行）：前端按 seq 去重，重启归零会让
            # 开着页面的用户把重启后的新日志全部判为旧序号丢弃
            self._persist_scan_log_seq()
            # 发布带 seq/time 的完整日志条目：SSE 客户端按 seq 去重并与环形回放同构
            self.hub.publish("scan_progress", log_entry)

        return cb

    def scan_progress_snapshot(self) -> list[dict]:
        with self._scan_progress_lock:
            return [dict(v) for v in self._scan_progress.values()]

    def scan_logs(self, after_seq: int = 0, limit: int = 200) -> dict:
        """环形扫描日志；after_seq 增量拉取（WebUI 轮询语义）。"""
        with self._scan_progress_lock:
            entries = [e for e in self._scan_logs if e["seq"] > after_seq]
            return {"entries": entries[-limit:], "last_seq": self._scan_log_seq}


def _scan_log_message(info: dict) -> str:
    """扫描进度 → 单行日志文本（中文，与 WebUI 语言一致；结构化字段另存）。"""
    phase = info.get("phase")
    run_id = info.get("scan_run_id")
    observed = info.get("observed_unique")
    expected = info.get("expected_total")
    suffix = f"（云端计数 {expected}）" if expected is not None else ""
    problems = info.get("problem_count") or 0
    problem_suffix = f"（问题 {problems} 条）" if problems else ""
    if phase == "started":
        return f"开始扫描（run #{run_id}）"
    if phase == "scanning":
        return (
            f"第 {info.get('page_no', 0) + 1} 页：本页 {info.get('page_items', 0)} 项，"
            f"累计 {observed} 项{suffix}{problem_suffix}"
        )
    if phase == "validating":
        return f"枚举完成（{info.get('pages_done', 0)} 页，累计 {observed} 项），正在校验清单…"
    if phase == "local_indexing":
        return f"本地索引：已扫描 {info.get('scanned', 0)} 个文件，匹配 {info.get('indexed', 0)} 个"
    if phase == "done":
        state = info.get("state") or "UNKNOWN"
        error = info.get("error_code")
        base = f"扫描结束：{state}（{info.get('pages_done', 0)} 页，{observed} 项）"
        return f"{base} · {error}" if error else base
    return f"扫描事件：{phase}（run #{run_id}）"
