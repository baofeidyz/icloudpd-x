"""ServiceContainer 核心：依赖装配与跨域的容器级辅助。"""

from __future__ import annotations

import logging
import os
import threading
from collections import deque
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from backend.app.adapters.base import ICloudAdapter
from backend.app.domain.completion_evaluator import CompletionEvaluator
from backend.app.domain.photo_size import (
    DEFAULT_PHOTO_SIZES,
    LEGACY_GLOBAL_KEY,
    PHOTO_SIZE_SETTING_PREFIX,
    expand_config,
    normalize_photo_sizes,
    photo_size_setting_key,
    photo_sizes_from_settings_row,
)
from backend.app.downloads import reports
from backend.app.downloads.downloader import ResourceDownloader
from backend.app.downloads.scrub import ScrubService
from backend.app.events import EventHub
from backend.app.inventory.scanner import InventoryScanner
from backend.app.jobs.queue import TaskQueue
from backend.app.jobs.worker import DownloadWorker
from backend.app.persistence.db import create_db_engine
from backend.app.persistence.models import Base, CloudResource
from backend.app.persistence.repos import resource_metadata_json
from backend.app.reconciliation.reconciler import Reconciler
from backend.app.service.accounts import AccountsMixin
from backend.app.service.pacing import PacingMixin
from backend.app.service.runtime import SCAN_LOG_SEQ_KEY, AccountRuntime, SyncControl
from backend.app.service.scanning import ScanningMixin
from backend.app.service.sync_completion import SyncCompletionWatcher
from backend.app.service.syncing import SyncingMixin

logger = logging.getLogger(__name__)


class ServiceContainer(AccountsMixin, ScanningMixin, SyncingMixin, PacingMixin):
    """服务容器：装配 Adapter / 扫描器 / 队列 / Worker / 差异 / 判定。

    按域分模块（service-completion-refactor）：账号装配见 accounts.py、
    适配器选择见 adapters.py、扫描编排见 scanning.py、同步编排见 syncing.py、
    节流画像见 pacing.py。本类只保留装配与容器级辅助。
    """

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
        # ever_started 跨重启恢复（KV）：从未显式启动过同步的部署不显示「恢复备份」
        from backend.app.persistence.models import Setting
        from backend.app.service.runtime import SYNC_EVER_STARTED_KEY

        with self.session_factory() as session:
            row = session.get(Setting, SYNC_EVER_STARTED_KEY)
        if row is not None and row.value == "true":
            self.sync_control.ever_started = True
        from backend.app.service.adapters import _default_fake_adapter

        self.adapter = adapter or _default_fake_adapter()
        # 适配器种类（real/fake/unavailable）：经 API 诚实披露，防止假登录误导
        self.adapter_kind: str = getattr(self.adapter, "kind", "fake")
        # 下载 URL 持久化兜底（审计 C2）：real adapter 重启后注册表为空，
        # 经此回调从 DB metadata_json 恢复扫描时登记的下载 URL
        provider = getattr(self.adapter, "set_metadata_provider", None)
        if provider is not None:
            provider(self._resource_metadata_provider)
        # photo_size 设置（如 adjusted，按账号）→ 扫描枚举/URL 刷新的额外纳管
        # 版本。回调现读 DB（每次扫描页一次主键查询），设置变更即时生效无需重启。
        photo_size_setter = getattr(self.adapter, "set_photo_size_provider", None)
        if callable(photo_size_setter):
            photo_size_setter(self._photo_sizes_for)
        # 会话失效 → auth 事件 → Telegram/SSE 主动提醒（边沿触发，适配器自去重）
        event_hub_setter = getattr(self.adapter, "set_event_hub", None)
        if callable(event_hub_setter):
            event_hub_setter(self.hub)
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
        # 暂停检查注入：用户点「暂停备份」后，进行中的流式下载立即中断（chunk 级）
        pause_setter = getattr(self.downloader, "set_pause_check", None)
        if callable(pause_setter):
            pause_setter(self.sync_control.is_paused)
        self.reconciler = Reconciler(self.session_factory, self.queue)
        self.evaluator = CompletionEvaluator(self.session_factory)
        self.scrub = ScrubService(self.session_factory, self.queue)
        self.scanner = InventoryScanner(self.adapter)
        # 校验（scrub）后台执行状态：WebUI 触发后立即返回，轮询读取结果
        # （全量批哈希可能耗时数分钟，同步 HTTP 会长期挂起且切页即断）
        self._scrub_lock = threading.Lock()
        self._scrub_running = False
        self._verify_loop_running = False  # 本地索引文件后台哈希核验循环在跑
        self.last_scrub_report: dict | None = None
        reports.interrupt(self.session_factory)
        self._active_report = None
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
        # 主账号兼容别名（account_id/library_id/last_scan_run_id/confirmation_run_id）
        # 为派生 property（见类尾部）：单一事实源 = primary_runtime 的库指针；
        # 无主账号时的写入落入 _legacy_* 兜底位（测试/装配前赋值路径）
        self._legacy_account_id: int | None = None
        self._legacy_library_id: str | None = None
        self._legacy_last_scan_run_id: int | None = None
        self._legacy_confirmation_run_id: int | None = None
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
        # seq 跨重启单调递增（KV 持久化）：前端按 seq 去重，重启归零会让开着
        # 的页面把新日志全部判为"旧序号"丢弃（部署后日志只剩刷新可见）
        self._scan_log_seq = self._restore_scan_log_seq()
        self._scan_progress_lock = threading.Lock()
        # 备份完成信号（通知阶段「备份完成」）：把 plan/task 事件流折叠为一条
        # sync 事件，供 Telegram / Webhook 等通知渠道订阅。仅构造不启动，
        # 线程生命周期归进程入口（main.py），与 scheduler 同级。
        self.sync_watcher = SyncCompletionWatcher(self.hub, self.queue.counts_by_state)

    def _restore_scan_log_seq(self) -> int:
        from backend.app.persistence.models import Setting

        try:
            with self.session_factory() as session:
                row = session.get(Setting, SCAN_LOG_SEQ_KEY)
            return int(row.value) if row is not None and str(row.value).isdigit() else 0
        except Exception:  # noqa: BLE001 —— 启动期读失败按 0 起（宁可重复不可丢序号）
            return 0

    def _persist_scan_log_seq(self) -> None:
        """环形日志 seq 落 KV（扫描热路径调用，失败绝不影响扫描）。"""
        from backend.app.persistence.models import Setting

        try:
            with self.session_factory() as session, session.begin():
                row = session.get(Setting, SCAN_LOG_SEQ_KEY)
                if row is None:
                    session.add(Setting(key=SCAN_LOG_SEQ_KEY, value=str(self._scan_log_seq)))
                else:
                    row.value = str(self._scan_log_seq)
        except Exception:  # noqa: BLE001
            logger.debug("persist scan_log_seq failed", exc_info=True)

    def _photo_sizes_ui(self, account_id: int) -> list[str]:
        """photo_size 设置的 UI 口径（候选值列表）；回退链 legacy 全局键 → 默认。"""
        from backend.app.persistence.models import Setting

        with self.session_factory() as session:
            row = session.get(Setting, photo_size_setting_key(account_id))
            if row is not None:
                return normalize_photo_sizes(photo_sizes_from_settings_row(row.value))
            legacy = session.get(Setting, LEGACY_GLOBAL_KEY)
            if legacy is not None:
                return normalize_photo_sizes(photo_sizes_from_settings_row(legacy.value))
        return normalize_photo_sizes(None)

    def _photo_sizes_for(self, account_id: int | None) -> frozenset[str] | None:
        """photo_size 生效集合（vendor 角色键）；适配器 role_for_size 的权威开关。

        - account_id：该账号配置（回退链 legacy 全局键 → 默认）→ 展开角色键；
        - None：全部账号配置的并集（URL 刷新兜底）—— 与单账号路径同一条回退
          链：legacy 全局键也参与并集；完全无任何配置行时回退默认配置（而非
          静态基线），保证刷新口径不会窄于扫描纳管口径（扫描路径无配置时按
          DEFAULT_PHOTO_SIZES 纳管，若并集路径回 None 会漏掉 adjusted 等版本
          的 URL 刷新）。
        """
        from backend.app.persistence.models import Setting

        with self.session_factory() as session:
            if account_id is None:
                rows = session.scalars(
                    select(Setting).where(Setting.key.like(f"{PHOTO_SIZE_SETTING_PREFIX}%"))
                ).all()
                sizes: set[str] | None = None
                for row in rows:
                    sizes = (sizes or set()) | photo_sizes_from_settings_row(row.value)
                legacy = session.get(Setting, LEGACY_GLOBAL_KEY)
                if legacy is not None:
                    sizes = (sizes or set()) | photo_sizes_from_settings_row(legacy.value)
                if sizes is None:
                    return expand_config(DEFAULT_PHOTO_SIZES)
                return expand_config(frozenset(sizes))
            row = session.get(Setting, photo_size_setting_key(account_id))
            if row is not None:
                return expand_config(photo_sizes_from_settings_row(row.value))
            legacy = session.get(Setting, LEGACY_GLOBAL_KEY)
            if legacy is not None:
                return expand_config(photo_sizes_from_settings_row(legacy.value))
        return expand_config(DEFAULT_PHOTO_SIZES)

    def _resource_metadata_provider(self, resource_key: str, version_key: str):
        """从 DB 读取资源元数据（含扫描时登记的下载 URL）。"""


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

    # ---------- 容器级辅助 ----------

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

    # ---------- 主账号兼容别名（派生 property，单一事实源见 runtime.library_runs）----------

    @property
    def account_id(self) -> int | None:
        rt = self.primary_runtime()
        return rt.account_id if rt is not None else self._legacy_account_id

    @account_id.setter
    def account_id(self, value: int | None) -> None:
        if self.primary_runtime() is None:
            self._legacy_account_id = value

    @property
    def library_id(self) -> str | None:
        rt = self.primary_runtime()
        return rt.library_external_id if rt is not None else self._legacy_library_id

    @library_id.setter
    def library_id(self, value: str | None) -> None:
        if self.primary_runtime() is None:
            self._legacy_library_id = value

    @property
    def last_scan_run_id(self) -> int | None:
        rt = self.primary_runtime()
        if rt is not None:
            return rt.last_scan_run_id
        return self._legacy_last_scan_run_id

    @last_scan_run_id.setter
    def last_scan_run_id(self, value: int | None) -> None:
        rt = self.primary_runtime()
        if rt is None:
            self._legacy_last_scan_run_id = value
        else:
            rt.last_scan_run_id = value

    @property
    def confirmation_run_id(self) -> int | None:
        rt = self.primary_runtime()
        if rt is not None:
            return rt.confirmation_run_id
        return self._legacy_confirmation_run_id

    @confirmation_run_id.setter
    def confirmation_run_id(self, value: int | None) -> None:
        rt = self.primary_runtime()
        if rt is None:
            self._legacy_confirmation_run_id = value
        else:
            rt.confirmation_run_id = value

    def scrub_status(self) -> dict:
        """校验执行状态 + 最近一次结果（WebUI 跨页数据源，切 tab 不丢）。"""
        from backend.app.persistence.models import VerificationRun

        with self.session_factory() as session:

            def latest(*conditions):
                row = session.scalar(
                    select(VerificationRun)
                    .where(*conditions)
                    .order_by(VerificationRun.id.desc())
                    .limit(1)
                )
                return reports.summary(row) if row else None

            done = VerificationRun.state != "RUNNING"
            return {
                "running": self._scrub_running,
                "active_run": latest(VerificationRun.state == "RUNNING"),
                "report": latest(done, VerificationRun.source != "index") or self.last_scrub_report,
                "manual": latest(done, VerificationRun.source.in_(["manual", "telegram"])),
                "scheduled": latest(done, VerificationRun.source == "scheduled"),
            }

    def trigger_scrub_background(self, mode="full", account_id=None, source="manual") -> dict:
        with self._scrub_lock:
            if self._scrub_running:
                return {"status": "running", **(self._active_report or {})}
            data = reports.begin(self.session_factory, source, mode, account_id)
            self._active_report = data.copy()
            self._scrub_running = True

        def _run():
            try:
                self.last_scrub_report = self._run_scrub_once(data)
            except Exception:
                logger.exception("background scrub failed")
            finally:
                with self._scrub_lock:
                    self._active_report = None
                    self._scrub_running = False

        threading.Thread(target=_run, daemon=True, name="scrub").start()
        return {
            "status": "scheduled",
            "run_id": data["run_id"],
            "mode": mode,
            "account_id": account_id,
        }

    def _dir_timezone(self):
        """目录时间换算的显式时区：TZ 环境变量 → ZoneInfo，失败回退 UTC。

        审计遗留修复：存储布局的拍摄时间换算不再依赖宿主进程隐式本地时区。
        """
        name = os.environ.get("TZ", "").strip()
        if name:
            try:
                return ZoneInfo(name)
            except Exception:  # noqa: BLE001 —— 非法 TZ 名诚实回退 UTC
                logger.warning("invalid TZ %r; directory time conversion falls back to UTC", name)
        return ZoneInfo("UTC")
