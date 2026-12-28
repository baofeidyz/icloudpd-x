"""Read-only dashboard summaries and paged history of retained runs and attempts."""

import os
import shutil
from typing import Literal

from fastapi import Query, Request
from sqlalchemy import select, tuple_

from backend.app.downloads.reports import summary
from backend.app.persistence.models import (
    CloudResource,
    Library,
    LibraryCursor,
    ScanRun,
    StorageRoot,
    SyncTask,
    TaskAttempt,
    VerificationRun,
)


def _available_space(session, runtimes):
    # A single free-space estimate only makes sense for a shared volume.
    roots = {rt.storage_root_id for rt in runtimes}
    paths = session.scalars(select(StorageRoot.root_path).where(StorageRoot.id.in_(roots))).all()
    try:
        if len(paths) == len(roots) and len({os.stat(path).st_dev for path in paths}) == 1:
            return shutil.disk_usage(paths[0]).free
    except OSError:
        pass
    return None


def activity(session, container, scheduler):
    scopes = [
        (aid, target.external_library_id)
        for aid in container.account_order
        for target in container.selected_scopes(aid)
    ]
    libraries = select(Library.id).where(
        tuple_(Library.account_id, Library.external_library_id).in_(scopes)
    )
    scans = (
        select(ScanRun)
        .where(
            ScanRun.library_id.in_(libraries),
            ScanRun.state == "COMPLETE",
            ScanRun.finished_at.is_not(None),
        )
        .order_by(ScanRun.finished_at.desc(), ScanRun.id.desc())
    )
    scan = session.scalar(scans.limit(1))
    full = session.scalar(scans.where(ScanRun.coverage_state == "COMPLETE_OBSERVED").limit(1))
    cursor = session.scalar(
        select(LibraryCursor)
        .where(LibraryCursor.library_id.in_(libraries))
        .order_by(LibraryCursor.checked_at.desc())
        .limit(1)
    )
    # An incremental check with no changes advances the cursor without a new manifest.
    checked = scan.finished_at if scan else None
    mode = ("incremental" if scan.coverage_state == "INCREMENTAL" else "full") if scan else None
    started = scan.started_at if scan else None
    changes = None
    count = scan.observed_unique_count if scan else None
    if cursor and (not checked or cursor.checked_at >= checked):
        checked = cursor.checked_at
        mode = cursor.mode
        changes = cursor.changes if mode == "incremental" else None
        if (
            not scan
            or scan.id != cursor.run_id
            or (mode == "incremental" and (scan.coverage_state != "INCREMENTAL" or not changes))
        ):
            started = None
            count = None
    report = session.scalar(
        select(VerificationRun)
        .where(VerificationRun.state == "SUCCEEDED", VerificationRun.source != "index")
        .order_by(VerificationRun.id.desc())
        .limit(1)
    )
    verification = summary(report) if report else {}
    last_download = session.scalar(
        select(TaskAttempt.ended_at)
        .where(TaskAttempt.outcome == "COMPLETED")
        .order_by(TaskAttempt.id.desc())
        .limit(1)
    )
    runtimes = list(container.account_runtimes.values())
    auth = [(rt.adapter or container.adapter).auth_state() for rt in runtimes]
    free = _available_space(session, runtimes)
    return {
        "last_scan_at": checked,
        "last_verification_at": verification.get("finished_at"),
        "activity": {
            "scan_started": started,
            "mode": mode,
            "changes": changes,
            "observed": count,
            "full_at": max(
                filter(
                    None, [full.finished_at if full else None, cursor.full_at if cursor else None]
                ),
                default=None,
            ),
            "verification": {
                k: verification.get(k) for k in ("mode", "started_at", "checked", "issues")
            },
            "last_download": last_download,
            "free_bytes": free,
            "connected": auth.count("AUTHENTICATED"),
            "needs_login": any(state in ("EXPIRED", "PENDING_MFA") for state in auth),
            "accounts": len(runtimes),
            "schedule": scheduler.dashboard_schedule() if scheduler else None,
        },
    }


def register_history(router, ctx):
    @router.get("/api/v1/dashboard/history/{kind}")
    def history(
        request: Request, kind: Literal["scan", "backup"], before: int | None = Query(None, gt=0)
    ) -> list[dict]:
        ctx.require_admin(request)
        with ctx.container.session_factory() as session:
            if kind == "scan":
                query = select(ScanRun).order_by(ScanRun.id.desc())
                if before:
                    query = query.where(ScanRun.id < before)
                return [
                    dict(
                        id=r.id,
                        at=r.finished_at or r.started_at,
                        state=r.state,
                        mode="incremental" if r.coverage_state == "INCREMENTAL" else "fullScan",
                        count=r.observed_unique_count,
                        error=r.error_code,
                    )
                    for r in session.scalars(query.limit(21))
                ]
            query = (
                select(TaskAttempt, CloudResource.original_filename)
                .join(SyncTask, SyncTask.id == TaskAttempt.task_id)
                .join(CloudResource, CloudResource.id == SyncTask.resource_id)
                .order_by(TaskAttempt.id.desc())
            )
            if before:
                query = query.where(TaskAttempt.id < before)
            return [
                dict(id=a.id, at=a.ended_at, name=name, state=a.outcome, error=a.error_code)
                for a, name in session.execute(query.limit(21))
            ]
