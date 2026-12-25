"""Durable verification reports: restart, retention and an unavailable storage volume."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from backend.app.downloads import reports
from backend.app.downloads.scrub import ScrubService
from backend.app.jobs.queue import TaskQueue
from backend.app.persistence.models import LocalFile, SyncTask, VerificationFinding, VerificationRun
from tests.unit.test_scrub import (
    CONTENT,  # noqa: F401 — shared content
    env,  # noqa: F401 — shared pytest fixture
)

setup = env


def stored(sf):
    with sf() as s:
        return [(r.id, r.state, reports.summary(r)) for r in s.scalars(select(VerificationRun).order_by(VerificationRun.id))]


def test_a_run_cut_off_by_a_restart_is_recorded_as_interrupted(setup):
    sf = setup["session_factory"]
    reports.begin(sf, "manual", "full")  # the process dies here: no result was written
    finished = reports.begin(sf, "scheduled", "fast")
    reports.save(sf, finished, "SUCCEEDED")

    reports.interrupt(sf)

    states = {run_id: (state, data.get("finished_at")) for run_id, state, data in stored(sf)}
    interrupted = [v for v in states.values() if v[0] == "INTERRUPTED"]
    assert len(interrupted) == 1 and interrupted[0][1]
    assert states[finished["run_id"]][0] == "SUCCEEDED"

    # Starting up again has nothing left to interrupt.
    reports.interrupt(sf)
    assert [state for _, state, _ in stored(sf)] == ["INTERRUPTED", "SUCCEEDED"]


@pytest.mark.parametrize(
    "days_old, unresolved, kept",
    [
        (10, 1, True),  # recent, still open
        (200, 1, True),  # old, still open: details stay until it is dealt with
        (200, 0, False),  # old and fully repaired: details expire
    ],
)
def test_report_details_stay_until_their_findings_are_settled(setup, days_old, unresolved, kept):
    sf = setup["session_factory"]
    data = reports.begin(sf, "manual", "full")
    data["started_at"] = (datetime.now(UTC) - timedelta(days=days_old)).isoformat()
    data["issues"] = 1 + unresolved
    with sf() as s, s.begin():
        s.add(SyncTask(id=900, resource_id=401, state="VERIFIED"))
    rows = [VerificationFinding(run_id=data["run_id"], account_id=1, kind="corrupt", relative_path="fixed.jpg", task_id=900)]
    rows += [
        VerificationFinding(run_id=data["run_id"], account_id=1, kind="missing", relative_path=f"gone-{n}.jpg")
        for n in range(unresolved)
    ]
    reports.save(sf, data, "SUCCEEDED", rows)
    reports.prune(sf)
    reports.prune(sf)  # idempotent

    with sf() as s:
        left = s.scalars(select(VerificationFinding).where(VerificationFinding.run_id == data["run_id"])).all()
        summary = reports.summary(s.get(VerificationRun, data["run_id"]))
    assert bool(left) is kept
    assert summary.get("details_expired", False) is not kept


def test_an_unavailable_volume_is_reported_and_nothing_is_downloaded(setup):
    sf = setup["session_factory"]
    setup["add_local"]("img.jpg", CONTENT)
    scrub = ScrubService(sf, TaskQueue(sf))
    storage = setup["storage"]
    away = storage.with_name("photos-unplugged")
    storage.rename(away)
    try:
        data = reports.run(scrub, sf, reports.begin(sf, "manual", "full"))
    finally:
        away.rename(storage)

    assert (data["checked"], data["hashed"], data["issues"]) == (1, 0, 1)
    assert data.get("missing", 0) == 0
    with sf() as s:
        finding = s.scalar(select(VerificationFinding))
        (file,) = s.scalars(select(LocalFile))
        tasks = s.scalars(select(SyncTask)).all()
    assert finding.kind == "offline"
    # The record is not marked missing and no repair is queued for a volume that is merely away.
    assert file.state == "ACTIVE" and file.sha256 == hashlib.sha256(CONTENT).hexdigest()
    assert tasks == []


def test_multiple_corrupt_paths_link_to_one_repair(setup, monkeypatch):
    sf = setup["session_factory"]
    for name in ("one.jpg", "two.jpg"):
        setup["add_local"](name, CONTENT)
        (setup["storage"] / name).write_bytes(b"damaged")
    monkeypatch.setattr(reports, "current_target", lambda factory, rid: rid == 401)
    queue = TaskQueue(sf)
    existing = queue.enqueue([401])[0]
    data = reports.run(ScrubService(sf, queue), sf, reports.begin(sf, "manual", "full"))
    assert (data["corrupt"], data["repair_tasks"]) == (2, 1)
    with sf() as s:
        assert list(s.scalars(select(VerificationFinding.task_id))) == [existing, existing]
        assert list(s.scalars(select(SyncTask.id))) == [existing]
