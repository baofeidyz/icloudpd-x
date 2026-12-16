"""指标（spec §14）：队列深度、错误分类计数、最近成功扫描、校验失败数。"""

from __future__ import annotations

from sqlalchemy import func, select

from backend.app.domain.enums import ScanState
from backend.app.persistence.models import ScanRun, SyncTask
from backend.app.service import ServiceContainer


def collect_metrics(container: ServiceContainer) -> dict:
    session_factory = container.session_factory
    with session_factory() as session:
        queue = dict(
            session.execute(
                select(SyncTask.state, func.count()).group_by(SyncTask.state)
            ).all()
        )
        last_success = session.scalars(
            select(ScanRun.finished_at)
            .where(ScanRun.state == ScanState.COMPLETE.value)
            .order_by(ScanRun.id.desc())
            .limit(1)
        ).first()
        error_counts = dict(
            session.execute(
                select(SyncTask.last_error_code, func.count())
                .where(SyncTask.last_error_code.is_not(None))
                .group_by(SyncTask.last_error_code)
            ).all()
        )
        corrupt_count = session.scalar(
            select(func.count())
            .select_from(SyncTask)
            .where(SyncTask.last_error_code == "VERIFY_FAILED")
        )
    return {
        "queue_depth": {
            "pending": queue.get("PENDING", 0),
            "downloading": queue.get("DOWNLOADING", 0),
            "verifying": queue.get("VERIFYING", 0),
            "retry_wait": queue.get("RETRY_WAIT", 0),
            "auth_required": queue.get("AUTH_REQUIRED", 0),
            "failed": queue.get("FAILED", 0),
            "verified": queue.get("VERIFIED", 0),
        },
        "error_counts": error_counts,
        "verify_failed_total": int(corrupt_count or 0),
        "last_successful_scan_at": last_success.isoformat() if last_success else None,
        "sync_paused": container.sync_control.is_paused(),
    }
