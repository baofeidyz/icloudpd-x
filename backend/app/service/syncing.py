"""同步编排域：显式同步触发、worker 线程池生命周期、启动恢复、scrub。"""

from __future__ import annotations

import logging
import os
import random
import threading
import time

from sqlalchemy import case, func, select, update

from backend.app.domain.enums import LocalFileState
from backend.app.downloads import reports
from backend.app.downloads.downloader import recover_orphans
from backend.app.lifecycle import stopping
from backend.app.persistence.models import LocalFile, ScanRun, Setting, StorageRoot
from backend.app.service.runtime import SYNC_EVER_STARTED_KEY, AccountRuntime

logger = logging.getLogger(__name__)


# Figures that change on their own; they inform and never gate a backup plan.
ESTIMATE_FIELDS = ("conflict", "bytes", "unknown_size", "history_bytes", "free_bytes")


class SyncingMixin:
    """同步编排：start_sync / worker 生命周期 / recover / trigger_scrub。"""

    def edit_preview(self, account_id=None, *, archive_only=False, estimate=False):
        """What an explicit backup would do for edited copies.

        The counts are the plan: ``sync/start`` refuses a plan that changed since
        the preview. ``estimate`` adds figures that move on their own (free space,
        the size of the history folder), so they are never part of that check.
        """
        from backend.app.downloads.edited import edit_actions

        preview = dict(download=0, replace=0, archive=0, runs={})
        if estimate:
            preview.update(dict.fromkeys(ESTIMATE_FIELDS, 0))
            preview["free_bytes"] = None
        with self.session_factory() as session:
            if estimate:
                for runtime in self.account_runtimes.values():
                    if account_id is not None and runtime.account_id != account_id:
                        continue
                    preview["conflict"] += self._edit_conflicts(session, runtime.account_id)
                    preview["history_bytes"] += self._history_bytes(session, runtime.account_id)
                preview["free_bytes"] = self._free_bytes(
                    account_id if account_id is not None else (self.account_order or [None])[0]
                )
            for runtime in self.account_runtimes.values():
                if account_id is not None and runtime.account_id != account_id:
                    continue
                if archive_only and self.edited_policy(runtime.account_id) != "update":
                    continue
                for target in self.selected_scopes(runtime.account_id):
                    rid = runtime.run_pointers(target.external_library_id)["last_scan_run_id"]
                    if rid is None:
                        continue
                    pending, replace, archive = edit_actions(
                        session, rid, archive_only=archive_only
                    )
                    preview["runs"][f"{runtime.account_id}:{target.external_library_id}"] = rid
                    preview["download"] += len(pending)
                    preview["replace"] += len(replace)
                    preview["archive"] += len(archive)
                    if estimate and (pending or replace):
                        self._add_expected_bytes(session, preview, rid, [*pending, *replace])
        return preview

    @staticmethod
    def _add_expected_bytes(session, preview, run_id, keys):
        """Space the planned downloads need. A size the cloud did not state is counted, not guessed."""
        from backend.app.persistence.models import CloudResource, ScanAssetResource

        for size in session.scalars(
            select(CloudResource.expected_size)
            .join(ScanAssetResource, ScanAssetResource.resource_id == CloudResource.id)
            .where(
                ScanAssetResource.scan_id == run_id,
                ScanAssetResource.required.is_(True),
                CloudResource.external_resource_key.in_(keys),
            )
        ):
            if size is None:
                preview["unknown_size"] += 1
            else:
                preview["bytes"] += size

    @staticmethod
    def _edit_conflicts(session, account_id):
        """Publications that stopped between stages and need a person to sort out."""
        from backend.app.downloads.edited import publication_lock
        from backend.app.persistence.models import CloudResource, EditCommit, Library

        with publication_lock:
            return int(
                session.scalar(
                    select(func.count())
                    .select_from(EditCommit)
                    .join(CloudResource, CloudResource.id == EditCommit.resource_id)
                    .join(Library, Library.id == CloudResource.library_id)
                    .where(Library.account_id == account_id, EditCommit.state == "CONFLICT")
                )
                or 0
            )

    def _history_bytes(self, session, account_id):
        """Logical size of the history folder next to an account's files."""
        from pathlib import Path


        folder = Path(self._account_root_path(account_id)) / ".icloudpd-history"
        try:
            return sum(p.stat().st_size for p in folder.iterdir() if p.is_file())
        except OSError:
            return 0

    def _free_bytes(self, account_id):
        """Free space on the volume that holds the account's files; None when unknown."""
        import shutil

        if account_id is None:
            return None
        try:
            return shutil.disk_usage(self._account_root_path(account_id)).free
        except OSError:
            return None

    def start_sync(self, account_id: int | None = None) -> dict[str, int]:
        """手动同步：以各库最近一次成功扫描为输入，生成确定性差异计划并入队（幂等）。

        与扫描彻底解耦：扫描只产出不可变清单；下载必须显式触发本方法。
        account_id=None → 对全部已装配账号逐库同步（与 start_scan 同一选库语义）。
        返回 ({account_id:library: scan_run_id}, {account_id:library: 计划文件数})；
        无成功扫描记 -1，扫描未完成记 -2（此时无计划文件数条目）。
        计划文件数 = 差异判定中会生成下载任务的资源数（含已在队列中的），
        供 WebUI 如实反馈「排了多少个文件」/「没有需要备份的新文件」。
        """
        if stopping.is_set():
            return {}, {}
        targets: list[AccountRuntime]
        if account_id is not None:
            runtime = self.account_runtimes.get(account_id)
            targets = [runtime] if runtime else []
        else:
            targets = [self.account_runtimes[a] for a in self.account_order]
        results: dict[str, int] = {}
        planned_counts: dict[str, int] = {}
        for runtime in targets:
            for target in self.selected_scopes(runtime.account_id):
                if stopping.is_set():
                    return results, planned_counts
                key = f"{runtime.account_id}:{target.external_library_id}"
                pointers = runtime.run_pointers(target.external_library_id)
                run_id = pointers["last_scan_run_id"]
                if run_id is None:
                    results[key] = -1  # 该库从未成功扫描过，无可同步清单
                    continue
                try:
                    # 内部拒绝非 COMPLETE 扫描（ValueError）
                    from backend.app.downloads.edited import (
                        cancel_superseded_edits,
                        retire_restored,
                    )

                    # Covers restarts and policy switches: no scan ran to withdraw them.
                    cancel_superseded_edits(self.session_factory, self._library_of(run_id))
                    retire_restored(self.session_factory, run_id)
                    plan = self.reconciler.build_plan(run_id)
                except ValueError:
                    results[key] = -2
                    continue
                planned_counts[key] = len(plan.task_resource_ids)
                with self.session_factory() as session:

                    run = session.get(ScanRun, run_id)
                    self.hub.publish("plan", {
                        "account_id": runtime.account_id,
                        "library": target.external_library_id,
                        "scan_run_id": run_id,
                        "state": run.state if run is not None else None,
                    })
                results[key] = run_id
        return results, planned_counts


    def _library_of(self, scan_run_id: int) -> int:
        with self.session_factory() as session:
            return session.get(ScanRun, scan_run_id).library_id

    def mark_sync_started(self) -> None:
        """显式同步成功启动后调用：持久化 ever_started（幂等，跨重启诚实）。

        仅在 sync/start 的计划非空检查通过后调用 —— 409 NO_SUCCESSFUL_SCAN
        不置位（从未成功同步过的部署保持「开始备份」语义）。
        """
        self.sync_control.mark_started()
        with self.session_factory() as session, session.begin():
            row = session.get(Setting, SYNC_EVER_STARTED_KEY)
            if row is None:
                session.add(Setting(key=SYNC_EVER_STARTED_KEY, value="true"))
            else:
                row.value = "true"

    # ---------- 同步编排 ----------

    def run_reconciliation(self, scan_run_id: int | None = None):
        target = scan_run_id or self.last_scan_run_id
        if target is None:
            raise ValueError("no successful scan available")
        return self.reconciler.build_plan(target)

    def start_workers(self, worker_count: int = 1) -> None:
        if stopping.is_set():
            return
        # 批次节流：每 worker 连续处理一个批次（默认 50–100 条，随机）后，
        # 随机休息 3–60 秒再继续下一批，避免长时间不间断请求（对 Apple 限速友好）。
        # 可用环境变量覆盖；测试与小数据量不受影响（不足一批不触发暂停）。
        batch_min = max(1, int(os.environ.get("DOWNLOAD_BATCH_MIN", "50")))
        batch_max = max(batch_min, int(os.environ.get("DOWNLOAD_BATCH_MAX", "100")))
        pause_min = max(0.0, float(os.environ.get("DOWNLOAD_PAUSE_MIN_S", "3")))
        pause_max = max(pause_min, float(os.environ.get("DOWNLOAD_PAUSE_MAX_S", "60")))

        def _loop(worker_idx: int) -> None:
            batch_limit = random.randint(batch_min, batch_max)
            entry = {"processed": 0, "limit": batch_limit, "pause_until": None}
            with self._pacing_lock:
                if worker_idx < len(self._pacing_states):
                    self._pacing_states[worker_idx] = entry
                else:
                    self._pacing_states.append(entry)
            while not stopping.is_set() and not self.worker.stop_event.is_set():
                if self.sync_control.is_paused():
                    self.worker.stop_event.wait(1.0)
                    continue
                try:
                    with self._pacing_lock:
                        self._inflight_downloads += 1
                    try:
                        result = self.worker.run_once()
                    finally:
                        with self._pacing_lock:
                            self._inflight_downloads -= 1
                    # 空闲或等待认证时不可热循环：立即返回会以 100% CPU 空转
                    if result is None or result == "paused_auth":
                        self.worker.stop_event.wait(1.0)
                        continue
                    with self._pacing_lock:
                        entry["processed"] += 1
                    if entry["processed"] >= entry["limit"]:
                        pause_s = random.uniform(pause_min, pause_max)
                        # 批间休息推迟到无在途下载时才开始：其他 worker 还在下载时休息
                        # 并不会减少对上游的请求，倒计时也只会让 UI 呈现
                        # 「边休息边下载」的矛盾状态（2026-12 用户反馈）
                        while not stopping.is_set() and not self.worker.stop_event.is_set():
                            with self._pacing_lock:
                                quiet = self._inflight_downloads == 0
                            if quiet:
                                break
                            self.worker.stop_event.wait(1.0)
                        if self.worker.stop_event.is_set():
                            continue
                        logger.info(
                            "download batch done (%d tasks); pausing %.0fs before next batch",
                            entry["processed"], pause_s,
                        )
                        # wait 而非 sleep：stop 信号可立即打断休息
                        with self._pacing_lock:
                            entry["pause_until"] = time.time() + pause_s
                        self.worker.stop_event.wait(pause_s)
                        new_limit = random.randint(batch_min, batch_max)
                        with self._pacing_lock:
                            entry["processed"] = 0
                            entry["limit"] = new_limit
                            entry["pause_until"] = None
                except Exception:  # noqa: BLE001
                    logger.exception("worker loop error")
                    self.worker.stop_event.wait(5.0)

        for i in range(max(1, min(3, worker_count))):
            t = threading.Thread(target=_loop, args=(i,), name=f"download-worker-{i}", daemon=True)
            t.start()
            self._workers.append(t)

    def restart_workers(self, worker_count: int = 1) -> None:
        """设置变更（download_workers）后重建 worker 线程池。"""
        self.stop_workers()
        deadline = time.monotonic() + 5
        for t in self._workers:
            t.join(max(0, deadline - time.monotonic()))
            if stopping.is_set():
                return
        self._workers.clear()
        if stopping.is_set():
            return
        self.worker.stop_event.clear()
        self.start_workers(worker_count=worker_count)

    def stop_workers(self) -> None:
        self.worker.request_stop()

    def recover_interrupted(self):
        """Startup only, before any schedulers or workers own leases."""
        from backend.app.downloads.downloader import recover_verified
        from backend.app.persistence.models import SyncTask

        recover_verified(self.session_factory, self.queue)

        with self.session_factory() as session, session.begin():
            count = session.execute(
                update(SyncTask)
                .where(SyncTask.state.in_(["DOWNLOADING", "VERIFYING"]))
                .values(state="PENDING", bytes_downloaded=0, lease_token=None, lease_until=None, next_attempt_at=None,
                        attempt_count=case((SyncTask.attempt_count > 0, SyncTask.attempt_count - 1), else_=0))
            ).rowcount
            scans = session.execute(
                update(ScanRun).where(ScanRun.state.in_(["CREATED", "SCANNING", "VALIDATING"]))
                .values(state="CANCELLED", error_code="INTERRUPTED", finished_at=func.now())
            ).rowcount

        logger.info("[Storage] interrupted downloads=%d scans=%d", count, scans)

    def recover(self, *, startup=False) -> dict:
        """启动恢复：过期 lease 回收 + 孤儿文件识别（T06，多账号全存储根）。

        附带把遗留的 AUTH_REQUIRED 任务放回队列：会话若仍无效，worker 首次
        尝试会重新标 AUTH_REQUIRED；若已恢复（静默续期成功），旧标记就是
        僵尸状态，不清掉会永久冻结队列（paused_by_auth）。
        """
        from backend.app.downloads.edited import recover_edits

        recover_edits(self.session_factory)
        if startup:
            self.recover_interrupted()
        recovered = self.queue.recover_expired_leases()
        auth_resumed = self.queue.reset_auth_required()


        with self.session_factory() as session:
            root_ids = session.scalars(select(StorageRoot.id)).all()
        orphans = {"part_removed": 0, "orphan_committed": 0}
        for rid in root_ids:
            if stopping.is_set():
                break
            result = recover_orphans(self.session_factory, rid)
            orphans["part_removed"] += result["part_removed"]
            orphans["orphan_committed"] += result["orphan_committed"]
        return {"recovered_tasks": recovered, "auth_resumed_tasks": auth_resumed, **orphans}

    def _begin_scrub_locked(self, source, mode, account_id=None):
        """Caller holds _scrub_lock. Publish the busy flag only with a durable run ID."""
        data = reports.begin(self.session_factory, source, mode, account_id)
        self._active_report = data.copy()
        self._scrub_running = True
        return data

    def trigger_scrub(self) -> dict:
        """Scheduled checks share the same run and lock as manual checks."""
        with self._scrub_lock:
            if self._scrub_running:
                return {"status": "running", **self._active_report}
            data = self._begin_scrub_locked("scheduled", "full")
        try:
            return self._run_scrub_once(data)
        finally:
            with self._scrub_lock:
                self._active_report = None
                self._scrub_running = False

    def _run_scrub_once(self, data) -> dict:
        try:
            return reports.run(self.scrub, self.session_factory, data)
        finally:
            if data["source"] != "index":
                self.hub.publish(
                    "verify",
                    {
                        "run_id": data["run_id"],
                        "summary": f"#{data['run_id']} {data['state']} · {data['checked']}/{data['total']} · ⚠ {data['issues']}",
                    },
                )
                reports.prune(self.session_factory)

    # ---------- 本地索引文件的后台哈希核验（默认开启） ----------

    def pending_verification_count(self) -> int:
        """等待哈希核验的文件数：ACTIVE 且尚无 SHA-256 基线（本地索引的 SIZE_MATCH 行）。"""
        with self.session_factory() as session:
            return int(session.scalar(
                select(func.count()).select_from(LocalFile).where(
                    LocalFile.state == LocalFileState.ACTIVE.value,
                    LocalFile.sha256.is_(None),
                )
            ) or 0)

    def verification_running(self) -> bool:
        with self._scrub_lock:
            return self._verify_loop_running

    def start_background_verification(self) -> dict:
        """后台自动核验本地索引文件：逐批哈希定基线，直到没有待核验文件。

        扫描结束（有本地索引命中）与服务启动时调用；无待核验文件时不起线程。
        每批经 scrub 的 _scrub_running 标志与手动「重新校验」互斥（绝不并发两个
        scrub 共用同一游标）。批间小憩，下载/扫描优先。
        """
        with self._scrub_lock:
            if self._verify_loop_running:
                return {"status": "running"}
        pending = self.pending_verification_count()
        if pending == 0:
            return {"status": "idle", "pending": 0}
        with self._scrub_lock:
            if self._verify_loop_running:
                return {"status": "running"}
            self._verify_loop_running = True

        pause_s = max(0.0, float(os.environ.get("VERIFY_BATCH_PAUSE_S", "5")))

        def _loop() -> None:
            logger.info("background verification started: %d files pending", pending)
            try:
                while not stopping.is_set():
                    data = self._begin_index_scrub()
                    if data is None:
                        logger.warning("background verification gave up: manual scrub busy")
                        return
                    try:
                        report = self._run_scrub_once(data)
                    finally:
                        with self._scrub_lock:
                            self._active_report = None
                            self._scrub_running = False
                    remaining = self.pending_verification_count()
                    logger.info(
                        "background verification batch: checked=%d promoted=%d corrupt=%d remaining=%d",
                        report["checked"], report["promoted"], report["corrupt"], remaining,
                    )
                    made_progress = report["promoted"] + report["corrupt"] + report["missing"] > 0
                    if remaining == 0 or not made_progress:
                        return
                    if stopping.wait(pause_s):
                        return
            except Exception:  # noqa: BLE001 —— 后台核验失败不拖垮容器
                logger.exception("background verification failed")
            finally:
                with self._scrub_lock:
                    self._verify_loop_running = False
                logger.info("background verification stopped")

        threading.Thread(target=_loop, daemon=True, name="verify-local").start()
        return {"status": "scheduled", "pending": pending}

    def _begin_index_scrub(self, timeout_s: float = 600.0) -> dict | None:
        """取 scrub 运行标志（与 trigger_scrub / trigger_scrub_background 互斥）。"""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            with self._scrub_lock:
                if not self._scrub_running:
                    return self._begin_scrub_locked("index", "fast")
            if stopping.wait(1.0):
                return None
        return None
