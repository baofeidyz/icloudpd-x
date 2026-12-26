"""Durable verification runs, independent of the rolling scrub cursor."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select

from backend.app.domain.enums import VerifyLevel
from backend.app.downloads.edited import publication_lock
from backend.app.lifecycle import stopping
from backend.app.persistence.models import (
    CloudResource,
    Library,
    LocalFile,
    ScanAssetResource,
    ScanRun,
    SyncTask,
    VerificationFinding,
    VerificationRun,
)


def now():
    return datetime.now(UTC).isoformat()


def summary(row):
    return dict(json.loads(row.summary), run_id=row.id, state=row.state, source=row.source)


def begin(factory, source, mode, account_id=None):
    data = dict(
        mode=mode,
        account_id=account_id,
        started_at=now(),
        total=0,
        checked=0,
        corrupt=0,
        missing=0,
        repair_tasks=0,
        promoted=0,
        hashed=0,
        hashed_bytes=0,
        skipped=0,
        issues=0,
        levels={level.value: 0 for level in VerifyLevel},
    )
    with factory() as s, s.begin():
        row = VerificationRun(source=source, state="RUNNING", summary=json.dumps(data))
        s.add(row)
        s.flush()
        return summary(row)


def save(factory, data, state="RUNNING", findings=()):
    data["state"] = state
    if state != "RUNNING":
        data["finished_at"] = now()
    with factory() as s, s.begin():
        row = s.get(VerificationRun, data["run_id"])
        row.state = state
        row.summary = json.dumps(data)
        s.add_all(findings)


def interrupt(factory):
    with factory() as s, s.begin():
        for row in s.scalars(select(VerificationRun).where(VerificationRun.state == "RUNNING")):
            row.state = "INTERRUPTED"
            row.summary = json.dumps(dict(summary(row), finished_at=now()))


def prune(factory):
    cutoff = (datetime.now(UTC) - timedelta(days=180)).isoformat()
    with factory() as s, s.begin():
        for n, row in enumerate(
            s.scalars(select(VerificationRun).order_by(VerificationRun.id.desc()))
        ):
            data = summary(row)
            if (
                data.get("details_expired")
                or not data["issues"]
                or (n < 20 and data["started_at"] >= cutoff)
            ):
                continue
            # Unresolved findings remain available, even outside the normal retention window.
            q = select(VerificationFinding.task_id).where(VerificationFinding.run_id == row.id)
            tasks = list(s.scalars(q))
            if any(
                not tid or not (task := s.get(SyncTask, tid)) or task.state != "VERIFIED"
                for tid in tasks
            ):
                continue
            s.execute(delete(VerificationFinding).where(VerificationFinding.run_id == row.id))
            row.summary = json.dumps(dict(data, details_expired=True))


def run(scrub, factory, data):
    """Freeze identity and baseline before processing. Never paginate on verified_at."""
    pending = []
    repair_ids = set()
    try:
        q = (
            select(
                LocalFile.id,
                LocalFile.resource_id,
                LocalFile.sha256,
                LocalFile.relative_path,
                Library.account_id,
                LocalFile.storage_root_id,
            )
            .join(CloudResource, CloudResource.id == LocalFile.resource_id)
            .join(Library, Library.id == CloudResource.library_id)
            .where(LocalFile.state == "ACTIVE")
            .order_by(LocalFile.id)
        )
        if data["account_id"] is not None:
            q = q.where(Library.account_id == data["account_id"])
        if data["source"] == "index":
            q = q.where(LocalFile.sha256.is_(None)).limit(scrub.batch_limit)
        with factory() as s:
            targets = s.execute(q).all()
        data["total"] = len(targets)
        save(factory, data)
        last = time.monotonic()
        for target in targets:
            if stopping.is_set():
                save(factory, data, "INTERRUPTED", pending)
                return data
            with publication_lock, factory() as session:
                lf = session.get(LocalFile, target.id)
                size = 0
                if (
                    not lf
                    or lf.state != "ACTIVE"
                    or (lf.resource_id, lf.sha256, lf.relative_path, lf.storage_root_id)
                    != (
                        target.resource_id,
                        target.sha256,
                        target.relative_path,
                        target.storage_root_id,
                    )
                ):
                    outcome = "changed"
                else:
                    scrub.last_size = 0
                    try:
                        outcome = scrub._check_file(session, lf, full=data["mode"] == "full")
                    except (OSError, ValueError):
                        session.rollback()
                        outcome = "read_error"
                    size = scrub.last_size
                    data["levels"][lf.verify_level] = data["levels"].get(lf.verify_level, 0) + 1
                quarantine = lf.relative_path if outcome == "corrupt" else None
            data["checked"] += 1
            if outcome == "fast":
                data["skipped"] += 1
            if outcome in ("ok", "promoted", "corrupt", "quarantine_failed"):
                data["hashed"] += 1
                data["hashed_bytes"] += size
            if outcome == "promoted":
                data["promoted"] += 1
            if outcome not in ("fast", "ok", "promoted"):
                data["issues"] += 1
                task_id = None
                if outcome in ("corrupt", "quarantine_failed"):
                    data["corrupt"] += 1
                if outcome == "missing":
                    data["missing"] += 1
                if quarantine and current_target(factory, target.resource_id):
                    tasks = scrub.queue.enqueue([target.resource_id])
                    if tasks:
                        task_id = tasks[0]
                        repair_ids.add(task_id)
                    data["repair_tasks"] = len(repair_ids)
                pending.append(
                    VerificationFinding(
                        run_id=data["run_id"],
                        account_id=target.account_id,
                        relative_path=target.relative_path,
                        kind=outcome,
                        quarantine=quarantine,
                        task_id=task_id,
                    )
                )
            if len(pending) >= 100 or time.monotonic() - last >= 0.5:
                save(factory, data, findings=pending)
                pending.clear()
                last = time.monotonic()
        save(factory, data, "SUCCEEDED", pending)
    except Exception:
        save(factory, data, "FAILED", pending)
        raise
    return data


def current_target(factory, rid):
    with factory() as s:
        resource = s.get(CloudResource, rid)
        if resource is None:
            return False
        latest = s.scalar(
            select(ScanRun)
            .where(ScanRun.library_id == resource.library_id)
            .order_by(ScanRun.id.desc())
            .limit(1)
        )
        return bool(
            latest
            and latest.state == "COMPLETE"
            and s.scalar(
                select(ScanAssetResource.required).where(
                    ScanAssetResource.scan_id == latest.id, ScanAssetResource.resource_id == rid
                )
            )
        )
