"""调度（spec §13）：

- 首次认证后：手动或配置开启每日全量扫描（默认每天 03:00 本地时区）。
- 当前清单的任务持续执行至终态，不等下一轮定时（worker 常驻）。
- 完成后确认扫描：首次成功扫描 + 全部任务完成后延迟触发（默认 15 分钟，可配）。
- 周期本地校验 scrub：默认每月。
- 历史保留期清理：仅删终态扫描记录，绝不动当前有效清单与资源映射。
- 并发安全：start_scan 返回 None 即合并（容器 scan_lock）。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import delete, select, update
from tzlocal import get_localzone

from backend.app.lifecycle import stopping
from backend.app.service import ServiceContainer

logger = logging.getLogger(__name__)

TERMINAL_SCAN_STATES = ("COMPLETE", "INCOMPLETE", "FAILED", "CANCELLED")

# 调度相关设置键（Setting 表，JSON 编码值）与默认值。
# 注：min_verify_level 的消费方在 evaluator/scrub 装配（service.py，他人所有权），
# 本模块不读取——已知未接项，见 change security-contract-fixes design D1。
SCHEDULER_SETTING_DEFAULTS: dict[str, Any] = {
    "daily_scan_enabled": True,
    "confirmation_scan_interval_minutes": 15,
    "scrub_interval_days": 30,
}


def read_scheduler_settings(container: ServiceContainer) -> dict[str, Any]:
    """读 Setting 表中调度相关键；缺省/损坏值/库不可用一律回退默认值。"""
    settings = dict(SCHEDULER_SETTING_DEFAULTS)
    try:
        from backend.app.persistence.models import Setting

        with container.session_factory() as session:
            rows = {r.key: r.value for r in session.scalars(select(Setting)).all()}
    except Exception:  # noqa: BLE001 —— 设置读取失败绝不阻断调度启动
        logger.exception("reading scheduler settings failed; using defaults")
        return settings
    for key in settings:
        if key in rows:
            try:
                settings[key] = json.loads(rows[key])
            except (TypeError, ValueError):
                logger.warning("setting %s not valid JSON; using default", key)
    return settings


class BackupScheduler:
    def __init__(
        self,
        container: ServiceContainer,
        daily_scan_hour: int = 3,
        confirmation_delay_minutes: int = 15,
        scrub_interval_days: int = 30,
        history_retention_days: int = 365,
        auto_scan: bool = True,
        settings_source: Callable[[ServiceContainer], dict[str, Any]] | None = None,
    ) -> None:
        self.container = container
        self.daily_scan_hour = daily_scan_hour
        self.confirmation_delay_minutes = confirmation_delay_minutes
        self.scrub_interval_days = scrub_interval_days
        self.history_retention_days = history_retention_days
        self.auto_scan = auto_scan
        # 设置源可注入（测试传 dict 函数）；默认读 Setting 表——
        # 写设置后调度行为真实变化（此前全项目无人读取，settings 写入不生效）
        self._settings_source = settings_source or read_scheduler_settings
        self._scheduler = BackgroundScheduler(timezone=get_localzone())
        self._confirmation_done = False

    # ---------- 设置生效（change: security-contract-fixes D1）----------

    def apply_settings(self) -> None:
        """读设置源并生效：启动时、PATCH /api/v1/settings 写库成功后调用。

        未 start 时只更新属性（不起线程、不重排）；已 start 时重排
        daily-scan / scrub 任务，确认扫描延迟属性即时生效（5 分钟 tick 读取）。
        """
        settings = self._settings_source(self.container)
        self.auto_scan = bool(settings.get("daily_scan_enabled", True))
        try:
            self.confirmation_delay_minutes = max(
                1, int(settings.get("confirmation_scan_interval_minutes", 15))
            )
            self.scrub_interval_days = max(1, int(settings.get("scrub_interval_days", 30)))
        except (TypeError, ValueError):
            logger.warning("invalid scheduler setting values; partial defaults kept")
        if self._scheduler.running:
            self._reschedule_jobs()
        logger.info(
            "scheduler settings applied: daily=%s confirm_delay=%dmin scrub=%dd",
            self.auto_scan, self.confirmation_delay_minutes, self.scrub_interval_days,
        )

    def dashboard_schedule(self):
        if not self._scheduler.running:
            return None

        def next_time(job_id):
            job = self._scheduler.get_job(job_id)
            return job.next_run_time if job else None

        return {"scan": next_time("daily-scan"), "verify": next_time("monthly-scrub")}

    def _reschedule_jobs(self) -> None:
        """按当前属性重排可变任务（已 start 才会调用）。"""
        if self._scheduler.get_job("daily-scan") is not None:
            self._scheduler.remove_job("daily-scan")
        if self.auto_scan:
            self._scheduler.add_job(
                self._daily_scan, "cron", hour=self.daily_scan_hour, minute=0,
                id="daily-scan", max_instances=1, coalesce=True,
            )
        if self._scheduler.get_job("monthly-scrub") is not None:
            self._scheduler.remove_job("monthly-scrub")
        self._scheduler.add_job(
            self._monthly_scrub, "interval", days=self.scrub_interval_days,
            id="monthly-scrub", max_instances=1, coalesce=True,
        )

    def start(self) -> None:
        self.apply_settings()  # 设置表值优先于构造默认值
        if self.auto_scan:
            self._scheduler.add_job(
                self._daily_scan, "cron", hour=self.daily_scan_hour, minute=0,
                id="daily-scan", max_instances=1, coalesce=True,
            )
        self._scheduler.add_job(
            self._maybe_confirmation_scan, "interval",
            minutes=5, id="confirmation-watch", max_instances=1,
        )
        # interval 语义（此前固定 cron(day=1)，scrub_interval_days 设置写入无效）
        self._scheduler.add_job(
            self._monthly_scrub, "interval", days=self.scrub_interval_days,
            id="monthly-scrub", max_instances=1, coalesce=True,
        )
        self._scheduler.add_job(
            self._prune_history, "cron", hour=5, minute=30,
            id="history-prune", max_instances=1,
        )
        self._scheduler.start()
        logger.info(
            "scheduler started: daily=%s h=%d confirm_delay=%dmin scrub=%dd",
            self.auto_scan, self.daily_scan_hour,
            self.confirmation_delay_minutes, self.scrub_interval_days,
        )

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    # ---------- 触发器 ----------

    def _daily_scan(self) -> None:
        if stopping.is_set():
            return
        if self.container.sync_control.is_paused():
            logger.info("daily scan skipped: sync paused")
            return
        # 兜底重读设置：API 装配不可达（settings 写入路径未接 scheduler）时仍生效
        if not bool(self._settings_source(self.container).get("daily_scan_enabled", True)):
            logger.info("daily scan skipped: disabled by settings")
            return
        # 多账号：仅扫描已认证账号（未认证账号的扫描只会得到 AUTH_REQUIRED）
        authenticated = [
            aid for aid in self.container.account_order
            if (self.container.account_runtimes[aid].adapter or self.container.adapter)
            .auth_state() == "AUTHENTICATED"
        ]
        if not authenticated:
            logger.info("daily scan skipped: no authenticated account")
            return
        for aid in authenticated:
            results = self.container.start_scan(account_id=aid,mode="auto")
            logger.info("daily scan account=%s runs=%s", aid, results)

    def _maybe_confirmation_scan(self) -> None:
        """首次成功扫描 + 目标任务全部终态 → 延迟确认扫描（逐账号 × 逐库，备份范围语义）。"""
        if stopping.is_set():
            return
        c = self.container
        # 每 (账号, 库) 独立判定：确认扫描完成即从待确认集合移除
        pending: list[tuple[int, str]] = []
        for aid in c.account_order:
            rt = c.account_runtimes[aid]
            for ext_id, pointers in rt.library_runs.items():
                if pointers["last_scan_run_id"] is not None and pointers["confirmation_run_id"] is None:
                    pending.append((aid, ext_id))
        # 兼容：内存无 library_runs 细分时回退旧字段（主库）
        if not pending:
            pending = [
                (aid, rt.library_external_id)
                for aid in c.account_order
                if (rt := c.account_runtimes[aid]).last_scan_run_id is not None
                and rt.confirmation_run_id is None
                and not rt.library_runs
            ]
        if not pending:
            self._confirmation_done = True
            return
        triggered_accounts: set[int] = set()
        for aid, ext_id in pending:
            if aid in triggered_accounts:
                continue  # 一次确认扫描覆盖该账号全部选中库
            rt = c.account_runtimes[aid]
            pointers = rt.library_runs.get(ext_id) or {
                "last_scan_run_id": rt.last_scan_run_id, "confirmation_run_id": None,
            }
            if pointers["last_scan_run_id"] is None:
                continue
            evaluation = c.evaluator.evaluate(pointers["last_scan_run_id"], confirmation_run_id=None)
            if evaluation.unresolved_tasks > 0 or evaluation.waiting_retry > 0:
                continue
            if evaluation.coverage_ok is False and evaluation.coverage!="INCREMENTAL":
                continue
            run_time = evaluation.scan_finished_at
            if run_time is None:
                continue
            if datetime.now(UTC) < run_time + timedelta(minutes=self.confirmation_delay_minutes):
                continue
            results = c.start_scan(confirmation=True, account_id=aid)
            if results:
                triggered_accounts.add(aid)
                logger.info("confirmation scan triggered: account=%s runs=%s", aid, results)

    def _monthly_scrub(self) -> None:
        if stopping.is_set():
            return
        report = self.container.trigger_scrub()
        logger.info("monthly scrub: %s", report)

    def _prune_history(self) -> None:
        """清理超期终态扫描记录（保留上一成功清单引用链不动）。"""
        if stopping.is_set():
            return
        cutoff = datetime.now(UTC) - timedelta(days=self.history_retention_days)
        with self.container.session_factory() as session, session.begin():
            from backend.app.persistence.models import ScanPage, ScanRun

            keep_ids = {
                rt.last_scan_run_id for rt in self.container.account_runtimes.values()
            } | {rt.confirmation_run_id for rt in self.container.account_runtimes.values()}
            # 备份范围：per-library 指针同样保留
            for rt in self.container.account_runtimes.values():
                for pointers in rt.library_runs.values():
                    keep_ids.add(pointers["last_scan_run_id"])
                    keep_ids.add(pointers["confirmation_run_id"])
            old_terminal = session.scalars(
                select(ScanRun.id).where(
                    ScanRun.state.in_(TERMINAL_SCAN_STATES),
                    ScanRun.started_at < cutoff,
                    ScanRun.id.not_in({rid for rid in keep_ids if rid is not None}),
                )
            ).all()
            if not old_terminal:
                return
            from backend.app.persistence.models import ScanAsset, ScanAssetResource

            # Each run owns an immutable copy of the manifest. Member rows have no
            # cascading delete, so removing only the run row fails the whole
            # transaction and nothing is ever reclaimed.
            session.execute(
                delete(ScanAssetResource).where(ScanAssetResource.scan_id.in_(old_terminal))
            )
            session.execute(delete(ScanAsset).where(ScanAsset.scan_id.in_(old_terminal)))
            # A kept run may name a pruned one as its predecessor.
            session.execute(
                update(ScanRun)
                .where(ScanRun.previous_run_id.in_(old_terminal))
                .values(previous_run_id=None)
            )
            session.execute(delete(ScanPage).where(ScanPage.run_id.in_(old_terminal)))
            session.execute(delete(ScanRun).where(ScanRun.id.in_(old_terminal)))
        logger.info("pruned %d old scan runs", len(old_terminal))
