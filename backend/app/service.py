"""服务容器：装配 Adapter / 扫描器 / 队列 / Worker / 差异 / 判定。

单进程单实例（spec §3）；SQLite 为权威；调度器只触发。
适配器选择见 build_default_adapter：默认自动探测真实栈；仅显式 ADAPTER=fake
才使用模拟库；依赖缺失时不许静默回退 fake（UnavailableAdapter 显式报错）。
"""

from __future__ import annotations

import json
import logging
import os
import random
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy.orm import Session, sessionmaker

from backend.app.adapters.base import AdapterError, ICloudAdapter
from backend.app.adapters.fake.adapter import (
    FakeAdapter,
    FakeAssetSpec,
    FakeFaults,
    FakeResourceSpec,
)
from backend.app.domain.completion import CompletionEvaluator
from backend.app.domain.enums import MediaType, ResourceRole
from backend.app.downloads.downloader import ResourceDownloader, recover_orphans
from backend.app.downloads.scrub import ScrubService
from backend.app.events import EventHub
from backend.app.inventory.scanner import InventoryScanner

if TYPE_CHECKING:
    from backend.app.domain.backup_scope import ScanTarget
from backend.app.jobs.queue import TaskQueue
from backend.app.jobs.worker import DownloadWorker
from backend.app.persistence.db import create_db_engine
from backend.app.persistence.models import Account, Base
from backend.app.persistence.repos import get_or_create_library
from backend.app.reconciliation.reconciler import Reconciler

logger = logging.getLogger(__name__)


@dataclass
class SyncControl:
    paused: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def set_paused(self, value: bool) -> None:
        with self._lock:
            self.paused = value

    def is_paused(self) -> bool:
        with self._lock:
            return self.paused


@dataclass
class AccountRuntime:
    """一个 Apple 账号的运行时装配：适配器会话、库、存储根、扫描指针。"""

    account_id: int
    account_key: str
    adapter: object | None
    library_external_id: str
    storage_root_id: int
    display_name: str | None = None
    last_scan_run_id: int | None = None  # 兼容别名：主库（primary-library）最近扫描
    confirmation_run_id: int | None = None
    # 备份范围：per-library 扫描指针（external_library_id → {last_scan_run_id, confirmation_run_id}）
    library_runs: dict[str, dict[str, int | None]] = field(default_factory=dict)

    def run_pointers(self, external_library_id: str) -> dict[str, int | None]:
        """取（或初始化）某库的扫描指针。"""
        return self.library_runs.setdefault(
            external_library_id, {"last_scan_run_id": None, "confirmation_run_id": None}
        )


class ServiceContainer:
    def __init__(
        self,
        db_url: str | None = None,
        adapter: ICloudAdapter | None = None,
        storage_root_path: str = "/photos",
        storage_root_id: int = 1,
        worker_count: int = 1,
    ) -> None:
        engine = create_db_engine(db_url)
        Base.metadata.create_all(engine)  # 迁移由 alembic 负责；此处兜底（测试环境）
        self.session_factory: sessionmaker[Session] = sessionmaker(
            bind=engine, expire_on_commit=False
        )
        self.hub = EventHub()
        self.sync_control = SyncControl()
        self.adapter = adapter or _default_fake_adapter()
        # 适配器种类（real/fake/unavailable）：经 API 诚实披露，防止假登录误导
        self.adapter_kind: str = getattr(self.adapter, "kind", "fake")
        # 下载 URL 持久化兜底（审计 C2）：real adapter 重启后注册表为空，
        # 经此回调从 DB metadata_json 恢复扫描时登记的下载 URL
        provider = getattr(self.adapter, "set_metadata_provider", None)
        if provider is not None:
            provider(self._resource_metadata_provider)
        self.queue = TaskQueue(self.session_factory, hub=self.hub)
        self.downloader = ResourceDownloader(
            self.adapter,
            self.session_factory,
            self.queue,
            storage_root_id=storage_root_id,
            target_resolver=self.resolve_download_target,
            layout_prefix_resolver=self._download_relative_prefix,
        )
        self.worker = DownloadWorker(self.session_factory, self.queue, self.downloader)
        # 暂停检查注入：用户点「暂停同步」后，进行中的流式下载立即中断（chunk 级）
        pause_setter = getattr(self.downloader, "set_pause_check", None)
        if callable(pause_setter):
            pause_setter(self.sync_control.is_paused)
        self.reconciler = Reconciler(self.session_factory, self.queue)
        self.evaluator = CompletionEvaluator(self.session_factory)
        self.scrub = ScrubService(self.session_factory, self.queue)
        self.scanner = InventoryScanner(self.adapter)
        self.storage_root_path = storage_root_path
        self.storage_root_id = storage_root_id
        # 迁移 preview 登记表（内存）：migration_id -> {"path", "candidate_ids"}
        # 候选明细本身持久化在 migration_candidate 表；此表仅支撑 apply 的 id 寻址。
        self.migration_previews: dict[str, dict] = {}
        # ---------- 多账号体系 ----------
        # account_id → 运行时（adapter、库、存储根、最近扫描）。单账号部署行为
        # 与旧版完全一致（首个账号沿用 storage_root_id=1 / PHOTOS_DIR 根）。
        self.account_runtimes: dict[int, AccountRuntime] = {}
        self.account_order: list[int] = []
        self._accounts_lock = threading.Lock()
        self.account_id: int | None = None  # 兼容别名：主账号（首个）
        self.library_id: str | None = None
        self.last_scan_run_id: int | None = None  # 兼容别名：主账号最近扫描
        self.confirmation_run_id: int | None = None
        self._workers: list[threading.Thread] = []
        # 批次节流画像（WebUI 展示）：每个 worker 的本批进度/上限/批间休息截止
        self._pacing_lock = threading.Lock()
        self._pacing_states: list[dict] = []
        # 全局在途下载数（正在 execute 的任务）：批间休息须等其归零再倒计时
        self._inflight_downloads = 0
        self._scan_lock = threading.Lock()  # 禁止并发扫描（spec §13，全局）
        # ---------- 扫描实时进度（WebUI 进度面板与日志的数据源） ----------
        # account_id → 最近一次扫描的实时进度（含终态，直到下次扫描覆盖）
        self._scan_progress: dict[int, dict] = {}
        self._scan_logs: deque[dict] = deque(maxlen=500)  # 环形日志，seq 单调递增
        self._scan_log_seq = 0
        self._scan_progress_lock = threading.Lock()

    def _resource_metadata_provider(self, resource_key: str, version_key: str):
        """从 DB 读取资源元数据（含扫描时登记的下载 URL）。"""
        from sqlalchemy import select

        from backend.app.persistence.models import CloudResource
        from backend.app.persistence.repos import resource_metadata_json

        with self.session_factory() as session:
            record = session.scalars(
                select(CloudResource).where(
                    CloudResource.external_resource_key == resource_key,
                    CloudResource.version_key == version_key,
                )
            ).first()
            if record is None:
                return None
            return resource_metadata_json(record) or None

    # ---------- 生命周期 ----------

    def bootstrap_account(self, account_key: str = "local", library_id: str = "primary-library") -> None:
        """兼容入口：引导全部持久化账号（旧签名保持可用）。"""
        self.bootstrap_accounts(default_account_key=account_key)

    def bootstrap_accounts(self, default_account_key: str = "local") -> None:
        """多账号引导：为 DB 中每个 Account 装配运行时（库/存储根/适配器）。

        - 无账号时创建默认账号（旧行为，key="local"）。
        - 首个账号沿用 storage_root_id=1 / PHOTOS_DIR（单账号部署零迁移）；
          后续账号各建独立 StorageRoot（PHOTOS_DIR/account-<id>/）。
        - real 适配器按账号惰性实例化（各账号独立会话/cookie 目录）；
          fake/unavailable 共享同一实例。
        """

        from sqlalchemy import select

        from backend.app.persistence.models import StorageRoot

        with self.session_factory() as session:
            accounts = session.scalars(select(Account).order_by(Account.id)).all()
            if not accounts:
                with self.session_factory() as session_b, session_b.begin():
                    account = Account(opaque_account_key=default_account_key)
                    session_b.add(account)
                    session_b.flush()
                    accounts = [account]
            # 首账号存储根（兼容旧布局）
            first_root = session.get(StorageRoot, self.storage_root_id)
            if first_root is None:
                with self.session_factory() as session_b, session_b.begin():
                    session_b.add(
                        StorageRoot(
                            id=self.storage_root_id,
                            label="photos",
                            root_path=self.storage_root_path,
                        )
                    )

        for index, account in enumerate(accounts):
            runtime = self._ensure_runtime(
                account.id, account.opaque_account_key,
                first=(index == 0),
                display_name=account.display_name,
            )
            self._restore_library_runs(runtime)
            self.account_runtimes[runtime.account_id] = runtime
            self.account_order.append(runtime.account_id)

        primary = self.primary_runtime()
        if primary is not None:
            self.account_id = primary.account_id
            self.library_id = primary.library_external_id
            self.last_scan_run_id = primary.last_scan_run_id
            self.confirmation_run_id = primary.confirmation_run_id
            # 主账号适配器作为容器默认（兼容既有 API/调度器路径）
            self.adapter = primary.adapter or self.adapter
            self.adapter_kind = getattr(self.adapter, "kind", self.adapter_kind)

    def _ensure_runtime(
        self, account_id: int, account_key: str, first: bool,
        display_name: str | None = None,
    ) -> AccountRuntime:
        """惰性装配账号运行时；已装配则直接复用。"""
        with self._accounts_lock:
            existing = self.account_runtimes.get(account_id)
            if existing is not None and account_id in self.account_order:
                return existing
            with self.session_factory() as session, session.begin():
                from backend.app.persistence.models import StorageRoot

                library = get_or_create_library(session, account_id, "primary-library")
                if first:
                    storage_root_id = self.storage_root_id
                else:
                    root = StorageRoot(
                        label=f"account-{account_id}",
                        root_path=f"{self.storage_root_path.rstrip('/')}/account-{account_id}",
                    )
                    session.add(root)
                    session.flush()
                    storage_root_id = root.id
            adapter = self._build_account_adapter(account_id, first=first)
            return AccountRuntime(
                account_id=account_id,
                account_key=account_key,
                adapter=adapter,
                library_external_id=library.external_library_id,
                storage_root_id=storage_root_id,
                display_name=display_name
                or (existing.display_name if existing else None),
                last_scan_run_id=existing.last_scan_run_id if existing else None,
                confirmation_run_id=existing.confirmation_run_id if existing else None,
            )

    def _restore_library_runs(self, runtime: AccountRuntime) -> None:
        """重启后从 DB 恢复各库扫描指针。

        - last_scan_run_id：每库最新一次 ScanRun（含被中断的 SCANNING ——
          诚实语义：中断扫描的覆盖状态就是"覆盖不确定"）
        - confirmation_run_id：ScanRun 无确认标记列，不可恢复 → None，
          调度器会在任务全部终态后自动补一次确认扫描（自愈）
        """
        from sqlalchemy import select

        from backend.app.persistence.models import Library, ScanRun

        with self.session_factory() as session:
            rows = session.execute(
                select(Library.external_library_id, ScanRun.id)
                .join(ScanRun, ScanRun.library_id == Library.id)
                .where(Library.account_id == runtime.account_id)
                .order_by(ScanRun.id.desc())
            ).all()
        seen: dict[str, int] = {}
        for ext_id, run_id in rows:
            if ext_id not in seen:
                seen[ext_id] = run_id
        for ext_id, run_id in seen.items():
            if ext_id in runtime.library_runs:
                continue  # 内存已有指针（运行中装配），绝不回退
            runtime.run_pointers(ext_id)["last_scan_run_id"] = run_id
        primary = runtime.run_pointers(runtime.library_external_id)
        if runtime.last_scan_run_id is None:
            runtime.last_scan_run_id = primary["last_scan_run_id"]

    def _build_account_adapter(self, account_id: int, first: bool = False):
        """为账号构造适配器：real → 独立实例（独立会话/cookie）；其余共享默认实例。

        首个账号复用容器默认适配器：其会话 cookie 就在部署时的 config_dir 根，
        重建实例会丢失已登录状态（向后兼容单账号部署）。
        """
        if self.adapter_kind != "real" or first:
            return self.adapter
        from backend.app.adapters.icloud.real import RealICloudAdapter

        # 以默认适配器的 config_dir 为基（保持与部署/测试一致的受限目录）；
        # 每账号独立子目录（各自 cookie/密码文件互不可见）
        base = getattr(self.adapter, "config_dir", None) or os.environ.get("CONFIG_DIR", "/config")
        account_config_dir = str(
            Path(base) / "accounts" / str(account_id)
        )
        adapter = RealICloudAdapter(config_dir=account_config_dir)
        adapter.set_metadata_provider(self._resource_metadata_provider)
        return adapter

    def primary_runtime(self) -> AccountRuntime | None:
        if self.account_order:
            return self.account_runtimes.get(self.account_order[0])
        return None

    def runtime_for(self, account_id: int | None) -> AccountRuntime | None:
        if account_id is None:
            return self.primary_runtime()
        return self.account_runtimes.get(account_id)

    def _rekey_runtime(self, runtime: AccountRuntime, account_key: str, display_name: str) -> None:
        """把默认未命名账号原地改绑为具体 Apple ID（保留适配器会话）。"""
        with self.session_factory() as session, session.begin():
            account = session.get(Account, runtime.account_id)
            if account is not None:
                account.opaque_account_key = account_key
                account.display_name = display_name
        runtime.account_key = account_key
        runtime.display_name = display_name

    def bind_primary_account(self, account_key: str, display_name: str) -> None:
        """主账号尚未绑定 Apple ID 时绑定之（旧 /auth/icloud 登录路径调用）。"""
        runtime = self.primary_runtime()
        if runtime is not None and runtime.display_name is None:
            self._rekey_runtime(runtime, account_key, display_name)

    def add_or_bind_account(self, account_key: str, display_name: str | None = None) -> int:
        """注册新账号；若唯一账号尚未绑定 Apple ID（默认 "local" 账号）则原地绑定。

        原地绑定保留现有适配器实例与其已登录会话（用户可能刚完成 WebUI 登录），
        避免为同一 Apple ID 拆出第二个适配器导致 session 丢失。
        """
        runtimes = [self.account_runtimes[a] for a in self.account_order]
        if len(runtimes) == 1 and runtimes[0].display_name is None:
            self._rekey_runtime(runtimes[0], account_key, display_name or "account")
            return runtimes[0].account_id
        return self.add_account(account_key, display_name)

    def add_account(self, account_key: str, display_name: str | None = None) -> int:
        """注册新 Apple 账号（认证流程经 /api/v1/accounts/{id}/icloud 续接）。"""
        from sqlalchemy import select

        with self.session_factory() as session, session.begin():
            existing = session.scalars(
                select(Account).where(Account.opaque_account_key == account_key)
            ).first()
            if existing is not None:
                account_id = existing.id
            else:
                account = Account(
                    opaque_account_key=account_key, display_name=display_name
                )
                session.add(account)
                session.flush()
                account_id = account.id
        if account_id not in self.account_order:
            runtime = self._ensure_runtime(
                account_id, account_key, first=not self.account_order,
                display_name=display_name,
            )
            with self._accounts_lock:
                self.account_runtimes[runtime.account_id] = runtime
                self.account_order.append(runtime.account_id)
            if not self.account_id:
                self.account_id = runtime.account_id
                self.library_id = runtime.library_external_id
                if runtime.adapter is not None and self.adapter_kind == "real":
                    self.adapter = runtime.adapter
        return account_id

    def account_storage_root(self, account_id: int) -> int:
        runtime = self.account_runtimes.get(account_id)
        return runtime.storage_root_id if runtime else self.storage_root_id

    def resolve_download_target(self, resource) -> tuple[object, int]:
        """按资源所属账号解析 (adapter, storage_root_id)；布局根（个人/共享独立目录）优先。"""
        from backend.app.persistence.models import Library

        with self.session_factory() as session:
            library = session.get(Library, resource.library_id)
            aid = library.account_id if library else None
        runtime = self.account_runtimes.get(aid) if aid is not None else None
        adapter = runtime.adapter or self.adapter if runtime is not None else self.adapter
        fallback_root = runtime.storage_root_id if runtime is not None else self.storage_root_id
        layout_root = self._library_storage_root(resource)
        return adapter, (layout_root if layout_root is not None else fallback_root)

    def start_workers(self, worker_count: int = 1) -> None:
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
            while not self.worker.stop_event.is_set():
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
                        while not self.worker.stop_event.is_set():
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
        for t in self._workers:
            t.join(timeout=5)
        self._workers.clear()
        self.worker.stop_event.clear()
        self.start_workers(worker_count=worker_count)

    def stop_workers(self) -> None:
        self.worker.request_stop()

    # ---------- 扫描编排 ----------

    def start_scan(
        self, confirmation: bool = False, account_id: int | None = None
    ) -> dict[int, int] | None:
        """禁止并发扫描（全局锁）；返回 {account_id: scan_run_id} 或 None（已有扫描进行中）。

        account_id=None → 扫描全部已装配账号（多账号语义）；单账号部署等价旧签名。
        兼容注意：旧调用方期望单 run_id；新返回 dict。API 层负责形态适配。
        """
        acquired = self._scan_lock.acquire(blocking=False)
        if not acquired:
            return None
        try:
            targets: list[AccountRuntime]
            if account_id is not None:
                runtime = self.account_runtimes.get(account_id)
                targets = [runtime] if runtime else []
            else:
                targets = [self.account_runtimes[a] for a in self.account_order]
            results: dict[str, int] = {}
            for runtime in targets:
                scan_targets = self.selected_scopes(runtime.account_id)
                for target in scan_targets:
                    with self.session_factory() as session, session.begin():
                        get_or_create_library(
                            session, runtime.account_id, target.external_library_id, target.scope
                        )
                    pointers = runtime.run_pointers(target.external_library_id)
                    run_id = self.scanner.run(
                        self.session_factory,
                        account_id=runtime.account_id,
                        external_library_id=target.external_library_id,
                        previous_run_id=pointers["last_scan_run_id"],
                        on_progress=self._scan_progress_callback(runtime, target.external_library_id),
                        routes=target.routes,
                    )
                    if confirmation:
                        pointers["confirmation_run_id"] = run_id
                    else:
                        pointers["last_scan_run_id"] = run_id
                    results[f"{runtime.account_id}:{target.external_library_id}"] = run_id
                    # 发布扫描终态事件（SSE + Telegram 共享）
                    with self.session_factory() as session:
                        from backend.app.persistence.models import ScanRun

                        run = session.get(ScanRun, run_id)
                        if run is not None:
                            self.hub.publish("scan", {
                                "account_id": runtime.account_id,
                                "library": target.external_library_id,
                                "scan_run_id": run_id,
                                "state": run.state,
                                "coverage": run.coverage_state,
                            })

                    # 注意：扫描到此为止——只产出不可变清单，绝不自动生成同步计划/入队。
                    # 下载必须显式调用 start_sync（WebUI「开始同步」或 POST /api/v1/sync/start）。
                # 范围外标记：不在最新目标集里的本地文件标记 OUT_OF_SCOPE（文件保留，绝不删除）
                self._mark_out_of_scope(runtime)
                # 兼容别名：主库指针镜像到 runtime 旧字段
                primary_ptr = runtime.run_pointers(runtime.library_external_id)
                runtime.last_scan_run_id = primary_ptr["last_scan_run_id"]
                runtime.confirmation_run_id = primary_ptr["confirmation_run_id"]
            # 兼容别名：主账号/主库指针
            primary = self.primary_runtime()
            if primary is not None:
                self.last_scan_run_id = primary.last_scan_run_id
                self.confirmation_run_id = primary.confirmation_run_id
            return results
        finally:
            self._scan_lock.release()

    def start_sync(self, account_id: int | None = None) -> dict[str, int]:
        """手动同步：以各库最近一次成功扫描为输入，生成确定性差异计划并入队（幂等）。

        与扫描彻底解耦：扫描只产出不可变清单；下载必须显式触发本方法。
        account_id=None → 对全部已装配账号逐库同步（与 start_scan 同一选库语义）。
        返回 {account_id:library: scan_run_id}；无成功扫描记 -1，扫描未完成记 -2。
        """
        targets: list[AccountRuntime]
        if account_id is not None:
            runtime = self.account_runtimes.get(account_id)
            targets = [runtime] if runtime else []
        else:
            targets = [self.account_runtimes[a] for a in self.account_order]
        results: dict[str, int] = {}
        for runtime in targets:
            for target in self.selected_scopes(runtime.account_id):
                key = f"{runtime.account_id}:{target.external_library_id}"
                pointers = runtime.run_pointers(target.external_library_id)
                run_id = pointers["last_scan_run_id"]
                if run_id is None:
                    results[key] = -1  # 该库从未成功扫描过，无可同步清单
                    continue
                try:
                    self.reconciler.build_plan(run_id)  # 内部拒绝非 COMPLETE 扫描（ValueError）
                except ValueError:
                    results[key] = -2
                    continue
                with self.session_factory() as session:
                    from backend.app.persistence.models import ScanRun

                    run = session.get(ScanRun, run_id)
                    self.hub.publish("plan", {
                        "account_id": runtime.account_id,
                        "library": target.external_library_id,
                        "scan_run_id": run_id,
                        "state": run.state if run is not None else None,
                    })
                results[key] = run_id
        return results

    def scan_in_progress(self) -> bool:
        return self._scan_lock.locked()

    # ---------- 备份范围 ----------

    def get_scope_config(self, account_id: int) -> dict:
        """读取账号范围配置（未配置/损坏 → 默认全量个人图库，诚实降级）。"""

        from backend.app.domain.backup_scope import parse_scope_config, scope_setting_key
        from backend.app.persistence.models import Setting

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
        from backend.app.domain.backup_scope import parse_scope_config, scope_setting_key
        from backend.app.persistence.models import Setting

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
        from backend.app.domain.backup_scope import scope_targets

        return scope_targets(self.get_scope_config(account_id))

    def cancel_out_of_scope_tasks(self, account_id: int) -> int:
        """范围变更后调用：把目标集之外库的遗留任务取消（PENDING/RETRY_WAIT/AUTH_REQUIRED/FAILED → CANCELLED）。

        不取消的话，旧范围时代入队的任务会被 worker 照常下载（范围外资源
        继续落盘，与用户意图矛盾）。相簿级裁剪不在此处理（任务粒度是库/资源，
        相簿裁剪由扫描目标 routes 控制）。DOWNLOADING 中的任务不取消，自然终态。
        """
        from sqlalchemy import select, update

        from backend.app.domain.enums import SyncTaskState
        from backend.app.persistence.models import CloudResource, Library, SyncTask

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
        from sqlalchemy import select, update

        from backend.app.domain.enums import SyncTaskState
        from backend.app.persistence.models import CloudResource, Library, SyncTask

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
        from backend.app.persistence.models import StorageRoot

        runtime = self.account_runtimes.get(account_id)
        root_id = runtime.storage_root_id if runtime is not None else self.storage_root_id
        with self.session_factory() as session:
            row = session.get(StorageRoot, root_id)
            return row.root_path if row is not None else self.storage_root_path

    def get_layout_config(self, account_id: int) -> dict:
        """账号存储布局（personal/shared 目录的绝对路径 + 各自 StorageRoot id）。"""
        from backend.app.domain.storage_layout import layout_setting_key, parse_layout_config
        from backend.app.persistence.models import Setting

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
        from sqlalchemy import select

        from backend.app.persistence.models import StorageRoot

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
        from backend.app.domain.storage_layout import layout_setting_key, parse_layout_config
        from backend.app.persistence.models import Setting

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
        from backend.app.domain.storage_layout import structure_prefix
        from backend.app.persistence.models import Library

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
        return structure_prefix(layout, metadata)

    def _library_storage_root(self, resource) -> int | None:
        """按资源所属图库解析布局存储根（personal/shared 各自独立目录）。"""
        from backend.app.domain.storage_layout import SHARED_ZONE_PREFIX
        from backend.app.persistence.models import Library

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

    def _mark_out_of_scope(self, runtime: AccountRuntime) -> None:
        """范围外标记：不在最新目标集里的本地文件标记 OUT_OF_SCOPE。

        目标集 = 选中范围内各库最新一次运行的 ScanAssetResource 并集。
        相簿模式下取消的相簿仍在同一库行内，因此必须按运行目标集判定，
        而不是按库判定。只改清单状态，文件保留在磁盘（绝不删除）；
        Evaluator 只统计 state=ACTIVE，范围外文件自然退出分母。
        """
        from sqlalchemy import select, update

        from backend.app.persistence.models import (
            CloudResource,
            Library,
            LocalFile,
            ScanAssetResource,
        )

        account_id = runtime.account_id
        resource_ids: set[int] = set()
        with self.session_factory() as session:
            for pointers in runtime.library_runs.values():
                last = pointers["last_scan_run_id"]
                if last is None:
                    continue
                resource_ids.update(
                    session.scalars(
                        select(ScanAssetResource.resource_id).where(
                            ScanAssetResource.scan_id == last
                        )
                    ).all()
                )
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
            if resource_ids:
                query = query.where(LocalFile.resource_id.not_in(resource_ids))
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

    # ---------- 同步编排 ----------

    def run_reconciliation(self, scan_run_id: int | None = None):
        target = scan_run_id or self.last_scan_run_id
        if target is None:
            raise ValueError("no successful scan available")
        return self.reconciler.build_plan(target)

    def adapter_ready(self) -> bool:
        """adapter 初始化完成与否：后台会话恢复进行中时为 CONNECTING。

        fake 等无 auth_state 能力的适配器视为始终就绪。
        """
        state = getattr(self.adapter, "auth_state", None)
        if state is None:
            return True
        try:
            return state() != "CONNECTING"
        except Exception:  # noqa: BLE001 —— 状态查询失败不阻塞启动
            return True

    def active_downloads(self) -> list[dict]:
        """正在下载的任务画像（文件名/已写字节/总字节），供 WebUI 实时进度。"""
        getter = getattr(self.downloader, "snapshot_active_downloads", None)
        return getter() if callable(getter) else []

    def recent_downloads(self) -> list[dict]:
        """最近完成的下载（最多 8 条），供 WebUI 进度面板「已完成」区。"""
        getter = getattr(self.downloader, "snapshot_recent_completed", None)
        return getter() if callable(getter) else []

    def download_pacing(self) -> dict | None:
        """批次节流画像：本批进度/上限 + 是否在批间休息（WebUI 展示）。"""
        with self._pacing_lock:
            states = [dict(s) for s in self._pacing_states]
        if not states:
            return None
        now = time.time()
        processed = min(sum(s["processed"] for s in states), sum(s["limit"] for s in states))
        limit = sum(s["limit"] for s in states)
        pauses = [s["pause_until"] for s in states if s["pause_until"]]
        pause_remaining = round(max(0.0, max(pauses) - now), 1) if pauses else None
        return {
            "workers": len(states),
            "processed": processed,
            "limit": limit,
            "pause_remaining": pause_remaining,
        }

    def recover(self) -> dict:
        """启动恢复：过期 lease 回收 + 孤儿文件识别（T06，多账号全存储根）。

        附带把遗留的 AUTH_REQUIRED 任务放回队列：会话若仍无效，worker 首次
        尝试会重新标 AUTH_REQUIRED；若已恢复（静默续期成功），旧标记就是
        僵尸状态，不清掉会永久冻结队列（paused_by_auth）。
        """
        recovered = self.queue.recover_expired_leases()
        auth_resumed = self.queue.reset_auth_required()
        from sqlalchemy import select

        from backend.app.persistence.models import StorageRoot

        with self.session_factory() as session:
            root_ids = session.scalars(select(StorageRoot.id)).all()
        orphans = {"part_removed": 0, "orphan_committed": 0}
        for rid in root_ids:
            result = recover_orphans(self.session_factory, rid)
            orphans["part_removed"] += result["part_removed"]
            orphans["orphan_committed"] += result["orphan_committed"]
        return {"recovered_tasks": recovered, "auth_resumed_tasks": auth_resumed, **orphans}

    def trigger_scrub(self) -> dict:
        report = self.scrub.run()
        return {
            "checked": report.checked,
            "corrupt": len(report.corrupt),
            "missing": len(report.missing_on_disk),
            "repair_tasks": len(report.repair_task_ids),
        }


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
    if phase == "done":
        state = info.get("state") or "UNKNOWN"
        error = info.get("error_code")
        base = f"扫描结束：{state}（{info.get('pages_done', 0)} 页，{observed} 项）"
        return f"{base} · {error}" if error else base
    return f"扫描事件：{phase}（run #{run_id}）"


class UnavailableAdapter:
    """真实适配器被要求/被自动选中但依赖栈不可用时的显式占位实现。

    绝不静默回退 Fake 演示库（spec §2 诚实原则）：所有认证/枚举/下载调用
    都以 ADAPTER_UNAVAILABLE 失败，WebUI/API 能看到真实原因，而不是收到
    一次假的 PENDING_MFA。
    """

    kind = "unavailable"

    def __init__(self, reason: str) -> None:
        self.unavailable_reason = reason

    def _reject(self) -> None:
        raise AdapterError("ADAPTER_UNAVAILABLE", self.unavailable_reason)

    def auth_state(self) -> str:
        return "UNAVAILABLE"

    def store_password(self, password: str) -> None:
        """与真实适配器签名对齐（API 层接受密码字段）；不可用适配器不落盘任何凭据。"""
        _ = password

    def begin_login(self, username: str, domain: str = "com") -> str:
        self._reject()
        return ""  # pragma: no cover

    def submit_mfa(self, code: str) -> str:
        self._reject()
        return ""  # pragma: no cover

    def ensure_authenticated(self) -> None:
        self._reject()

    def list_library_scopes(self) -> list:
        self._reject()
        return []  # pragma: no cover

    def fetch_page(self, library_id: str, cursor, page_size: int):
        self._reject()

    def build_download(self, resource_key: str, version_key: str):
        self._reject()

    def stream_download(self, instruction, write_chunk):
        self._reject()


def build_default_adapter(config_dir: str) -> ICloudAdapter | None:
    """选择 iCloud 适配器；返回 None 表示显式 fake（由容器构造演示库）。

    优先级：环境变量 ADAPTER > CONFIG_DIR/adapter 文件（内容 real/fake）>
    自动探测（真实适配器栈可导入 → real）。

    - real（显式或自动探测可用）→ RealICloudAdapter（延迟 import）。
    - fake（显式）→ None：仅当用户明确要求时才使用模拟库。
    - 要求 real 但依赖缺失/导入失败 → UnavailableAdapter：启动日志告警 +
      认证 API 返回 ADAPTER_UNAVAILABLE，绝不静默回退 fake。
    - 未知 ADAPTER 值：告警后按自动探测处理。
    fake 路径不触碰网络栈。
    """
    kind = os.environ.get("ADAPTER", "").strip().lower()
    if not kind:
        marker = Path(config_dir) / "adapter"
        if marker.is_file():
            kind = marker.read_text().strip().lower()

    if kind and kind not in ("real", "fake"):
        logger.warning("unknown ADAPTER value %r; falling back to auto-detection", kind)
        kind = ""

    if kind == "fake":
        logger.info("adapter selection: fake (explicitly requested)")
        return None

    from backend.app.adapters.icloud import real as real_mod

    available, detail = real_mod.real_adapter_available()
    if not available:
        if kind == "real":
            logger.error(
                "ADAPTER=real requested but the real adapter stack is unavailable: %s", detail
            )
        else:
            logger.warning(
                "real iCloud adapter unavailable (%s); iCloud authentication is disabled. "
                "Set ADAPTER=fake to use the demo library instead.",
                detail,
            )
        return UnavailableAdapter(detail)

    logger.info("adapter selection: real (config_dir=%s)", config_dir)
    return real_mod.RealICloudAdapter(config_dir=config_dir)


def _default_fake_adapter() -> FakeAdapter:
    """开发/无账号环境的默认模拟库：含 Live Photo、视频、版本与错误场景资源。"""
    assets: list[FakeAssetSpec] = [
        FakeAssetSpec(
            asset_id=f"demo-{i:04d}",
            media_type=MediaType.IMAGE,
            resources=[FakeResourceSpec(key=f"demo-img-{i:04d}", version="v1", size=1024 * 100)],
        )
        for i in range(50)
    ]
    assets.append(
        FakeAssetSpec(
            asset_id="demo-live-0001",
            media_type=MediaType.IMAGE,
            resources=[
                FakeResourceSpec(key="demo-live-0001-img", version="v1", size=2048),
                FakeResourceSpec(
                    key="demo-live-0001-mov", version="v1", role=ResourceRole.LIVE_MOTION,
                    media_type=MediaType.VIDEO, size=4096,
                ),
            ],
        )
    )
    return FakeAdapter(assets, faults=FakeFaults(require_mfa=True), page_size=20)
