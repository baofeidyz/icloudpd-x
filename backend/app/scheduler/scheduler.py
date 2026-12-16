"""调度（spec §13）：

- 首次认证后：手动或配置开启每日全量扫描（默认每天 03:00 本地时区）。
- 当前清单的任务持续执行至终态，不等下一轮定时（worker 常驻）。
- 完成后确认扫描：首次成功扫描 + 全部任务完成后延迟触发（默认 15 分钟，可配）。
- 周期本地校验 scrub：默认每月。
- 历史保留期清理：仅删终态扫描记录，绝不动当前有效清单与资源映射。
- 并发安全：start_scan 返回 None 即合并（容器 scan_lock）。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import delete, select
from tzlocal import get_localzone

from backend.app.service import ServiceContainer

logger = logging.getLogger(__name__)

TERMINAL_SCAN_STATES = ("COMPLETE", "INCOMPLETE", "FAILED", "CANCELLED")


class BackupScheduler:
    def __init__(
        self,
        container: ServiceContainer,
        daily_scan_hour: int = 3,
        confirmation_delay_minutes: int = 15,
        scrub_interval_days: int = 30,
        history_retention_days: int = 365,
        auto_scan: bool = True,
    ) -> None:
        self.container = container
        self.daily_scan_hour = daily_scan_hour
        self.confirmation_delay_minutes = confirmation_delay_minutes
        self.scrub_interval_days = scrub_interval_days
        self.history_retention_days = history_retention_days
        self.auto_scan = auto_scan
        self._scheduler = BackgroundScheduler(timezone=get_localzone())
        self._confirmation_done = False

    def start(self) -> None:
        if self.auto_scan:
            self._scheduler.add_job(
                self._daily_scan, "cron", hour=self.daily_scan_hour, minute=0,
                id="daily-scan", max_instances=1, coalesce=True,
            )
        self._scheduler.add_job(
            self._maybe_confirmation_scan, "interval",
            minutes=5, id="confirmation-watch", max_instances=1,
        )
        self._scheduler.add_job(
            self._monthly_scrub, "cron", day=1, hour=4, minute=0,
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
        self._scheduler.shutdown(wait=False)

    # ---------- 触发器 ----------

    def _daily_scan(self) -> None:
        if self.container.sync_control.is_paused():
            logger.info("daily scan skipped: sync paused")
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
            results = self.container.start_scan(account_id=aid)
            logger.info("daily scan account=%s runs=%s", aid, results)

    def _maybe_confirmation_scan(self) -> None:
        """首次成功扫描 + 目标任务全部终态 → 延迟确认扫描（逐账号 × 逐库，备份范围语义）。"""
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
            if evaluation.coverage_ok is False:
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
        report = self.container.trigger_scrub()
        logger.info("monthly scrub: %s", report)

    def _prune_history(self) -> None:
        """清理超期终态扫描记录（保留上一成功清单引用链不动）。"""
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
            session.execute(
                delete(ScanPage).where(ScanPage.run_id.in_(old_terminal))
            )
            session.execute(delete(ScanRun).where(ScanRun.id.in_(old_terminal)))
        logger.info("pruned %d old scan runs", len(old_terminal))
