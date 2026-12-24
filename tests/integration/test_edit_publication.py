"""Publication of edited copies against a temporary directory, failing at every stage.

Nothing here touches a real library. Every test asks the same three questions:
does the original keep its bytes, is the previous edition still recoverable, and
does the database name the file that is really on disk?
"""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from backend.app.adapters.fake.adapter import FakeResourceSpec
from backend.app.domain.dtos import AssetDTO
from backend.app.domain.enums import MediaType, ResourceRole
from backend.app.downloads import edited, reports
from backend.app.persistence.models import (
    CloudResource,
    EditCommit,
    LocalFile,
    Setting,
    StorageRoot,
    SyncTask,
)
from tests.integration.test_incremental_edits import (  # noqa: F401 — fixture and helpers
    build,
    delta,
    resource_id,
)
from tests.integration.test_incremental_edits import (
    setup as _setup,
)

setup = _setup  # noqa: F811 — the shared pytest fixture

JPEG = b"\xff\xd8\xff"
HEIC = b"\x00\x00\x00\x18ftypheic" + b"\x00" * 8


def content(version):
    """Distinct, valid-looking bytes per edition name."""
    return JPEG + version.encode()[-1:]


class Crash(Exception):
    """Stands in for the process dying between two stages."""


def sha(data):
    return hashlib.sha256(data).hexdigest()


def original(c, root):
    """Back up the untouched original through the normal pipeline."""
    c.queue.enqueue([resource_id(c, "v1")])
    assert c.worker.run_once() == "VERIFIED"
    path = root / "original.jpg"
    return path, path.read_bytes()


def staged(c, root, version, data=None, *, sync=True):
    """A claimed task whose bytes are downloaded, ready to commit.

    ``sync`` first makes ``version`` the current edition in the projection, as a
    scan would; tests that arrange the projection themselves pass ``False``.
    """
    if sync:
        delta(c, c.adapter.assets[0].resources[0], version)
    with c.session_factory() as s:
        resource = s.scalar(select(CloudResource).where(CloudResource.version_key == version))
        rid = s.scalar(select(StorageRoot.id).where(StorageRoot.root_path == str(root)))
        waiting = s.scalar(
            select(func.count())
            .select_from(SyncTask)
            .where(
                SyncTask.resource_id == resource.id,
                SyncTask.state.in_(("PENDING", "RETRY_WAIT")),
            )
        )
    with c.session_factory() as s_:
        leased = s_.scalar(
            select(SyncTask.id).where(
                SyncTask.resource_id == resource.id,
                SyncTask.state.in_(("DOWNLOADING", "VERIFYING")),
            )
        )
    if leased is not None:
        # Left behind by a simulated crash; startup recovery would requeue it.
        with c.session_factory() as s_, s_.begin():
            s_.get(SyncTask, leased).state = "CANCELLED"
    if not waiting:
        c.queue.enqueue([resource.id])
    task, lease = c.queue.claim_next()
    assert task is not None
    data = content(version) if data is None else data
    assert c.queue.mark_verifying(task, lease, len(data))
    part = root / f".part-{version}"
    part.write_bytes(data)
    return SimpleNamespace(resource=resource, rid=rid, task=task, lease=lease, part=part, data=data)


def publish(c, root, version, data=None, *, sync=True):
    s = staged(c, root, version, data, sync=sync)
    edited.commit(
        c.session_factory,
        s.rid,
        s.resource,
        "x-adjusted.jpg",
        s.part,
        sha(s.data),
        s.task,
        s.lease,
    )
    assert c.queue.mark_verified(s.task, s.lease)
    return s.data


def history(root):
    folder = root / ".icloudpd-history"
    return sorted(p.read_bytes() for p in folder.iterdir()) if folder.is_dir() else []


def files(root):
    return sorted(p.name for p in root.iterdir() if not p.name.startswith("."))


def ledger(c, root):
    """(version, path, state, on-disk digest equals the recorded one) per local file."""
    with c.session_factory() as s:
        rows = s.execute(
            select(
                CloudResource.version_key,
                LocalFile.relative_path,
                LocalFile.state,
                LocalFile.sha256,
            )
            .join(CloudResource, CloudResource.id == LocalFile.resource_id)
            .where(LocalFile.state == "ACTIVE")
        ).all()
    return sorted(
        (
            version,
            path,
            state,
            (root / path).is_file() and sha((root / path).read_bytes()) == digest,
        )
        for version, path, state, digest in rows
    )


def commits(c):
    with c.session_factory() as s:
        return sorted(
            (version, state)
            for version, state in s.execute(
                select(CloudResource.version_key, EditCommit.state)
                .join(CloudResource, CloudResource.id == EditCommit.resource_id)
                .order_by(EditCommit.id)
            )
        )


def assert_consistent(c, root, original_path, original_bytes):
    assert original_path.read_bytes() == original_bytes
    rows = ledger(c, root)
    assert rows and all(matched for *_, matched in rows)


# ---------- happy paths ----------


def test_first_edition_then_repeated_replacements(setup):
    c, orig, root = setup
    original_path, original_bytes = original(c, root)

    publish(c, root, "crop")
    assert (root / "x-adjusted.jpg").read_bytes() == content("crop")
    assert history(root) == []

    publish(c, root, "filter")
    publish(c, root, "crop")
    publish(c, root, "final")
    assert (root / "x-adjusted.jpg").read_bytes() == content("final")
    assert history(root) == sorted([content("crop"), content("crop"), content("filter")])
    assert files(root) == ["original.jpg", "x-adjusted.jpg"]
    assert commits(c) == [
        ("crop", "ARCHIVED"),
        ("crop", "ARCHIVED"),
        ("filter", "ARCHIVED"),
        ("final", "CURRENT"),
    ]
    assert_consistent(c, root, original_path, original_bytes)


def test_replayed_task_for_the_edition_on_disk_changes_nothing(setup):
    c, orig, root = setup
    original_path, original_bytes = original(c, root)
    publish(c, root, "crop")
    publish(c, root, "filter")
    before = ((root / "x-adjusted.jpg").read_bytes(), history(root), ledger(c, root), commits(c))

    publish(c, root, "filter")
    assert (
        (root / "x-adjusted.jpg").read_bytes(),
        history(root),
        ledger(c, root),
        commits(c),
    ) == before
    assert_consistent(c, root, original_path, original_bytes)


def test_extension_change_keeps_both_editions_and_restore_archives_both(setup):
    c, orig, root = setup
    original_path, original_bytes = original(c, root)
    publish(c, root, "crop")
    publish(c, root, "heic", HEIC)
    assert files(root) == ["original.jpg", "x-adjusted.heic", "x-adjusted.jpg"]
    assert (root / "x-adjusted.jpg").read_bytes() == content("crop")
    assert {k: c.edit_preview()[k] for k in ("download", "replace", "archive")} == {
        "download": 0,
        "replace": 0,
        "archive": 0,
    }

    delta(c, orig, None)
    assert c.edit_preview()["archive"] == 2
    c.start_sync()
    assert files(root) == ["original.jpg"]
    assert history(root) == sorted([HEIC, content("crop")])
    assert_consistent(c, root, original_path, original_bytes)


@pytest.fixture()
def keep(tmp_path, monkeypatch):
    monkeypatch.setenv("ICLOUDPD_AUTO_DELTA", "*")
    c, fake, orig, root = build(tmp_path)
    with c.session_factory() as s, s.begin():
        s.add(Setting(key=f"edited_policy:{c.account_id}", value="keep"))
    c.start_scan(mode="auto")
    return c, orig, root


def test_keep_policy_stores_each_edition_and_replays_quietly(keep):
    c, orig, root = keep
    original_path, original_bytes = original(c, root)
    delta(c, orig, "crop")
    publish(c, root, "crop")
    delta(c, orig, "filter")
    publish(c, root, "filter")
    names = files(root)
    assert names == [
        "original.jpg",
        f"x-adjusted-{resource_id(c, 'crop')}.jpg",
        f"x-adjusted-{resource_id(c, 'filter')}.jpg",
    ]
    before = (history(root), ledger(c, root), commits(c))
    publish(c, root, "crop")
    assert (history(root), ledger(c, root), commits(c)) == before
    assert_consistent(c, root, original_path, original_bytes)


# ---------- crashes between stages ----------


@pytest.mark.parametrize("point", ["before_replace", "after_replace"])
def test_crash_while_replacing_is_recovered_by_the_journal(setup, monkeypatch, point):
    c, orig, root = setup
    original_path, original_bytes = original(c, root)
    publish(c, root, "crop")
    s = staged(c, root, "filter")

    def crash(*args, **kwargs):
        raise Crash

    # Scoped: the simulated crash must not outlive the stage it belongs to.
    with monkeypatch.context() as m, pytest.raises(Crash):
        if point == "before_replace":
            m.setattr(os, "replace", crash)
        else:
            m.setattr(edited, "_finalize", crash)
        edited.commit(
            c.session_factory,
            s.rid,
            s.resource,
            "x-adjusted.jpg",
            s.part,
            sha(s.data),
            s.task,
            s.lease,
        )
    target = root / "x-adjusted.jpg"
    if point == "before_replace":
        assert target.read_bytes() == content("crop")
        assert ("filter", "PREPARED") in commits(c)
    else:
        # Replaced on disk but not yet recorded: the journal still knows both digests.
        assert target.read_bytes() == content("filter")
        assert [row for row in ledger(c, root) if row[1] == "x-adjusted.jpg"] == [
            ("crop", "x-adjusted.jpg", "ACTIVE", False)
        ]

    edited.recover_edits(c.session_factory)
    assert ("filter", "PREPARED") not in commits(c)
    if point == "before_replace":
        assert target.read_bytes() == content("crop")
        assert ("filter", "INTERRUPTED") in commits(c)
        publish(c, root, "filter")
    else:
        assert ("filter", "CURRENT") in commits(c)
    assert target.read_bytes() == content("filter")
    # A crash before the replace leaves the copy it had just archived in place;
    # the retry adds its own. History only ever grows.
    assert history(root).count(content("crop")) == (2 if point == "before_replace" else 1)
    assert_consistent(c, root, original_path, original_bytes)


@pytest.mark.parametrize("point", ["before_link", "after_link"])
def test_crash_while_publishing_the_first_edition(setup, monkeypatch, point):
    c, orig, root = setup
    original_path, original_bytes = original(c, root)
    delta(c, orig, "crop")
    s = staged(c, root, "crop")

    def crash(*args, **kwargs):
        raise Crash

    with monkeypatch.context() as m, pytest.raises(Crash):
        m.setattr(edited, "_publish_new" if point == "before_link" else "_finalize", crash)
        edited.commit(
            c.session_factory,
            s.rid,
            s.resource,
            "x-adjusted.jpg",
            s.part,
            sha(s.data),
            s.task,
            s.lease,
        )
    target = root / "x-adjusted.jpg"
    assert target.exists() is (point == "after_link")

    edited.recover_edits(c.session_factory)
    assert ("crop", "PREPARED") not in commits(c)
    if point == "before_link":
        assert ("crop", "INTERRUPTED") in commits(c)
        assert ledger(c, root) == [("v1", "original.jpg", "ACTIVE", True)]
        publish(c, root, "crop")
    else:
        assert ("crop", "CURRENT") in commits(c)
    assert target.read_bytes() == content("crop")
    assert not [p for p in root.iterdir() if p.name.startswith(".part-")]
    assert_consistent(c, root, original_path, original_bytes)


# ---------- volumes without hard links, and full disks ----------


@pytest.mark.parametrize("code", [errno.EPERM, errno.ENOTSUP, errno.EXDEV])
def test_volumes_without_hard_links_get_verified_copies(setup, monkeypatch, code):
    c, orig, root = setup
    original_path, original_bytes = original(c, root)

    def no_links(src, dst):
        raise OSError(code, "hard links are not available")

    monkeypatch.setattr(os, "link", no_links)
    publish(c, root, "crop")
    publish(c, root, "filter")
    (archived,) = history(root)
    assert archived == content("crop")
    kept = next((root / ".icloudpd-history").iterdir())
    # Two files, not two names for one inode.
    assert os.stat(kept).st_ino != os.stat(root / "x-adjusted.jpg").st_ino
    assert files(root) == ["original.jpg", "x-adjusted.jpg"]

    delta(c, orig, None)
    c.start_sync()
    assert files(root) == ["original.jpg"]
    assert history(root) == sorted([content("crop"), content("filter")])
    assert_consistent(c, root, original_path, original_bytes)


@pytest.mark.parametrize("code", [errno.EIO, errno.ENOSPC])
def test_real_link_failure_never_falls_back_to_a_copy(setup, monkeypatch, code):
    c, orig, root = setup
    original_path, original_bytes = original(c, root)
    publish(c, root, "crop")
    s = staged(c, root, "filter")

    def failing(src, dst):
        raise OSError(code, "link failed")

    monkeypatch.setattr(os, "link", failing)
    with pytest.raises(OSError):
        edited.commit(
            c.session_factory,
            s.rid,
            s.resource,
            "x-adjusted.jpg",
            s.part,
            sha(s.data),
            s.task,
            s.lease,
        )
    assert (root / "x-adjusted.jpg").read_bytes() == content("crop")
    assert history(root) == []
    assert ("filter", "PREPARED") not in commits(c)
    assert_consistent(c, root, original_path, original_bytes)


def test_disk_filling_up_while_copying_leaves_no_partial_history(setup, monkeypatch):
    c, orig, root = setup
    original_path, original_bytes = original(c, root)
    publish(c, root, "crop")
    s = staged(c, root, "filter")

    def no_links(src, dst):
        raise OSError(errno.EPERM, "hard links are not available")

    def runs_out(src, dst, length):
        dst.write(b"\x00" * 16)
        raise OSError(errno.ENOSPC, "no space left on device")

    monkeypatch.setattr(os, "link", no_links)
    monkeypatch.setattr(shutil, "copyfileobj", runs_out)
    with pytest.raises(OSError):
        edited.commit(
            c.session_factory,
            s.rid,
            s.resource,
            "x-adjusted.jpg",
            s.part,
            sha(s.data),
            s.task,
            s.lease,
        )
    assert history(root) == []
    assert (root / "x-adjusted.jpg").read_bytes() == content("crop")
    assert ("filter", "PREPARED") not in commits(c)
    assert_consistent(c, root, original_path, original_bytes)


# ---------- other people's files ----------


def second_asset_edit(c, version):
    """Bring another asset's edition into the projection with the same file name."""
    other = c.adapter.assets[1].resources[0]
    spec = FakeResourceSpec(
        "master@b:edited_image:adjusted",
        version,
        role=ResourceRole.EDITED_IMAGE,
        size=4,
        filename="x-adjusted.jpg",
    )
    asset = AssetDTO("b", MediaType.IMAGE, (other.to_dto(), spec.to_dto()))
    c.adapter.zone_changes = lambda *args: ([asset], set(), "b/" + version, 1)
    c.start_scan(mode="incremental")


def test_same_name_from_another_asset_gets_its_own_stable_path(setup):
    c, orig, root = setup
    original_path, original_bytes = original(c, root)
    publish(c, root, "crop")
    second_asset_edit(c, "b-one")
    publish(c, root, "b-one", sync=False)
    other = f"x-adjusted-{resource_id(c, 'b-one')}.jpg"
    assert files(root) == ["original.jpg", other, "x-adjusted.jpg"]
    assert (root / other).read_bytes() == content("b-one")
    assert (root / "x-adjusted.jpg").read_bytes() == content("crop")
    # Its own later edition still lands on its own path.
    second_asset_edit(c, "b-two")
    publish(c, root, "b-two", sync=False)
    assert (root / other).read_bytes() == content("b-two")
    assert (root / "x-adjusted.jpg").read_bytes() == content("crop")
    assert history(root) == [content("b-one")]
    assert_consistent(c, root, original_path, original_bytes)


def test_user_files_and_links_at_the_edit_name_are_never_touched(setup, tmp_path):
    c, orig, root = setup
    original_path, original_bytes = original(c, root)
    (root / "x-adjusted.jpg").write_bytes(b"user photo")
    outside = tmp_path / "elsewhere.jpg"
    outside.write_bytes(b"elsewhere")
    (root / "y-adjusted.jpg").symlink_to(outside)

    publish(c, root, "crop")
    managed = f"x-adjusted-{resource_id(c, 'crop')}.jpg"
    publish(c, root, "filter")
    assert files(root) == ["original.jpg", managed, "x-adjusted.jpg", "y-adjusted.jpg"]
    assert (root / "x-adjusted.jpg").read_bytes() == b"user photo"
    assert (root / "y-adjusted.jpg").is_symlink() and outside.read_bytes() == b"elsewhere"
    assert (root / managed).read_bytes() == content("filter")
    assert_consistent(c, root, original_path, original_bytes)


def test_file_swapped_in_by_someone_else_blocks_replacement(setup):
    c, orig, root = setup
    original_path, original_bytes = original(c, root)
    publish(c, root, "crop")
    s = staged(c, root, "filter")
    replacement = root / "someone-else.jpg"
    replacement.write_bytes(JPEG + b"u")
    os.replace(replacement, root / "x-adjusted.jpg")

    with pytest.raises(ValueError, match="modified"):
        edited.commit(
            c.session_factory,
            s.rid,
            s.resource,
            "x-adjusted.jpg",
            s.part,
            sha(s.data),
            s.task,
            s.lease,
        )
    assert (root / "x-adjusted.jpg").read_bytes() == JPEG + b"u"
    assert history(root) == []
    assert original_path.read_bytes() == original_bytes
    # The record still names the edition it verified; recovery leaves the file alone.
    edited.recover_edits(c.session_factory)
    assert (root / "x-adjusted.jpg").read_bytes() == JPEG + b"u"


def test_swapping_in_identical_bytes_loses_nothing(setup):
    """Content is what matters: a file replaced by an identical copy is safe to update."""
    c, orig, root = setup
    original_path, original_bytes = original(c, root)
    publish(c, root, "crop")
    s = staged(c, root, "filter")
    replacement = root / "someone-else.jpg"
    replacement.write_bytes(content("crop"))
    os.replace(replacement, root / "x-adjusted.jpg")
    edited.commit(
        c.session_factory,
        s.rid,
        s.resource,
        "x-adjusted.jpg",
        s.part,
        sha(s.data),
        s.task,
        s.lease,
    )
    assert (root / "x-adjusted.jpg").read_bytes() == content("filter")
    assert history(root) == [content("crop")]
    assert_consistent(c, root, original_path, original_bytes)


@pytest.mark.parametrize("change", ["lease-expired", "policy-switched"])
def test_task_that_lost_its_right_to_publish_cannot(setup, change):
    c, orig, root = setup
    original_path, original_bytes = original(c, root)
    publish(c, root, "crop")
    s = staged(c, root, "filter")
    with c.session_factory() as s_, s_.begin():
        if change == "lease-expired":
            s_.get(SyncTask, s.task).lease_until = datetime.now(UTC) - timedelta(seconds=1)
        else:
            s_.get(Setting, f"edited_policy:{c.account_id}").value = "original"
    with pytest.raises(ValueError):
        edited.commit(
            c.session_factory,
            s.rid,
            s.resource,
            "x-adjusted.jpg",
            s.part,
            sha(s.data),
            s.task,
            s.lease,
        )
    assert (root / "x-adjusted.jpg").read_bytes() == content("crop")
    # A lease that lapsed on the way leaves a journal; recovery closes it without writing.
    edited.recover_edits(c.session_factory)
    assert ("filter", "PREPARED") not in commits(c) and ("filter", "CURRENT") not in commits(c)
    assert_consistent(c, root, original_path, original_bytes)


# ---------- corruption: quarantine, repair, and the failed quarantine ----------


def corrupt_in_place(path, data):
    stat = path.stat()
    path.write_bytes(data)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))


def test_quarantined_edition_is_republished_on_its_stable_path(setup):
    c, orig, root = setup
    original_path, original_bytes = original(c, root)
    publish(c, root, "crop")
    corrupt_in_place(root / "x-adjusted.jpg", content("final"))

    data = reports.begin(c.session_factory, "manual", "full")
    assert reports.run(c.scrub, c.session_factory, data)["corrupt"] == 1
    assert not (root / "x-adjusted.jpg").exists()
    (quarantined,) = [p for p in root.iterdir() if p.name.startswith(".corrupt-")]
    assert quarantined.read_bytes() == content("final")

    # The repair task created by the scrub downloads the edition again.
    repair = staged(c, root, "crop", sync=False)
    assert repair.resource.id == resource_id(c, "crop")
    edited.commit(
        c.session_factory,
        repair.rid,
        repair.resource,
        "x-adjusted.jpg",
        repair.part,
        sha(repair.data),
        repair.task,
        repair.lease,
    )
    assert c.queue.mark_verified(repair.task, repair.lease)
    assert (root / "x-adjusted.jpg").read_bytes() == content("crop")
    # The damaged bytes stay available as evidence.
    assert quarantined.read_bytes() == content("final")
    assert ("crop", "SUPERSEDED") in commits(c) and ("crop", "CURRENT") in commits(c)
    assert history(root) == []
    assert_consistent(c, root, original_path, original_bytes)


def test_failed_quarantine_keeps_the_file_and_blocks_any_overwrite(setup):
    c, orig, root = setup
    original_path, original_bytes = original(c, root)
    publish(c, root, "crop")
    corrupt_in_place(root / "x-adjusted.jpg", content("final"))
    s = staged(c, root, "filter")  # an older task that is still in flight

    os.chmod(root, 0o500)
    try:
        data = reports.begin(c.session_factory, "manual", "full")
        assert reports.run(c.scrub, c.session_factory, data)["corrupt"] == 1
        with pytest.raises(ValueError, match="modified"):
            edited.commit(
                c.session_factory,
                s.rid,
                s.resource,
                "x-adjusted.jpg",
                s.part,
                sha(s.data),
                s.task,
                s.lease,
            )
        plan = c.reconciler.build_plan(c.last_scan_run_id)
        assert resource_id(c, "crop") not in plan.task_resource_ids
    finally:
        os.chmod(root, 0o700)

    assert (root / "x-adjusted.jpg").read_bytes() == content("final")
    with c.session_factory() as s:
        row = s.scalar(select(LocalFile).where(LocalFile.relative_path == "x-adjusted.jpg"))
        assert (row.state, row.verify_level) == ("ACTIVE", "CORRUPT")
    assert history(root) == []
    assert original_path.read_bytes() == original_bytes
