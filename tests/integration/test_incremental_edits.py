"""No network or real media: synthetic zone, temporary storage and database."""

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from backend.app.adapters.base import AuthRequiredError, RateLimitedError
from backend.app.adapters.fake.adapter import FakeAdapter, FakeAssetSpec, FakeResourceSpec
from backend.app.adapters.icloud.vendor_gateway import RebuildRequired, read_changes
from backend.app.domain.dtos import AssetDTO
from backend.app.domain.enums import MediaType, ResourceRole
from backend.app.downloads import edited
from backend.app.persistence.models import (
    CloudAsset,
    CloudResource,
    EditCommit,
    Library,
    LibraryCursor,
    LocalFile,
    ScanAsset,
    ScanAssetResource,
    ScanRun,
    Setting,
    StorageRoot,
    SyncTask,
)
from backend.app.secrets.store import SecretStore
from backend.app.service import ServiceContainer
from backend.app.service.scanning import BaselineRequired


def test_empty_page_and_loop():
    zone = {"id": {"zoneName": "SharedSync"}, "endpoint": "https://example.invalid"}

    def page(t, more):
        return {"zones": [dict(zoneID=zone["id"], syncToken=t, moreComing=more, records=[])]}

    pages = iter([page("b", True), page("c", False), page("a", True)])
    lib = SimpleNamespace(
        service_endpoint=zone["endpoint"],
        session=SimpleNamespace(
            post=lambda *a, **k: SimpleNamespace(status_code=200, json=lambda: next(pages))
        ),
    )
    assert read_changes(lib, zone, "a") == ({}, "c", 2)
    with pytest.raises(RebuildRequired):
        read_changes(lib, zone, "a")


def build(tmp_path):
    """Container over the fake adapter with a scripted zone, before any scan."""

    orig = FakeResourceSpec("master:original_image:original", "v1", filename="original.jpg")
    fake = FakeAdapter(
        [
            FakeAssetSpec("a", resources=[orig]),
            FakeAssetSpec("b", resources=[FakeResourceSpec("other", "v1")]),
        ]
    )
    fake._auth = "AUTHENTICATED"
    fake.cursor_store = SecretStore(tmp_path / "keys")
    fake.set_scan_account = lambda aid: None
    fake.zone_changes = lambda *args: ([], set(), "first", 1)
    fake._config_sizes = lambda: {"original", "adjusted"}
    fake.zone_checkpoint = lambda route: ({"id": "primary"}, "first")
    # Like the real adapter, a full scan states plainly when an asset carries no edit.
    plain_dto = fake._asset_dto

    def unedited_dto(spec):
        dto = plain_dto(spec)
        if any(r.external_resource_key.endswith(":adjusted") for r in dto.resources):
            return dto
        return replace(dto, confirmed_unedited=True)

    fake._asset_dto = unedited_dto
    root = tmp_path / "photos"
    root.mkdir()
    c = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path / 'app.db'}",
        adapter=fake,
        storage_root_path=str(root),
    )
    c.bootstrap_account()
    return c, fake, orig, root


@pytest.fixture()
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("ICLOUDPD_AUTO_DELTA", "*")
    c, fake, orig, root = build(tmp_path)
    enable_edits(c)
    c.start_scan(mode="auto")
    assert c.checkpoint_status()[0]["mode"] == "full"
    return c, orig, root


def enable_edits(c):
    with c.session_factory() as s, s.begin():
        s.add(Setting(key=f"edited_policy:{c.account_id}", value="update"))


def edit_spec(version):
    return FakeResourceSpec(
        "master@a:edited_image:adjusted",
        version,
        role=ResourceRole.EDITED_IMAGE,
        size=4,
        filename="x-adjusted.jpg",
    )


def asset_state(orig, version):
    """Asset ``a`` as the zone reports it: original only, or original plus one edit version."""
    resources = [orig.to_dto()] + ([edit_spec(version).to_dto()] if version else [])
    return AssetDTO("a", MediaType.IMAGE, tuple(resources), confirmed_unedited=not version)


def cloud_edit(c, orig, version):
    """Make the fake library itself carry the edit, so full scans and downloads see it."""
    c.adapter.assets[0].resources = [orig, edit_spec(version)] if version else [orig]


def delta(c, orig, version):
    c.adapter.zone_changes = lambda *args: (
        [asset_state(orig, version)],
        set(),
        version or "end",
        1,
    )
    c.start_scan(mode="incremental")


def quiet(c):
    """Later zone reads return nothing new at the committed token."""
    _, token = checkpoint(c)
    c.adapter.zone_changes = lambda *args: ([], set(), token, 1)


def checkpoint(c):
    with c.session_factory() as s:
        row = s.scalar(select(LibraryCursor))
        return row.run_id, c.adapter.cursor_store.get(row.token_ref)


def resource_id(c, version):
    with c.session_factory() as s:
        return s.scalar(select(CloudResource.id).where(CloudResource.version_key == version))


def task_state(c, task_id):
    with c.session_factory() as s:
        return s.get(SyncTask, task_id).state


def test_delta_replay_and_no_disk_walk(setup, monkeypatch):
    c, orig, _ = setup
    before = c.last_scan_run_id
    status = c.checkpoint_status()[0]
    monkeypatch.setenv("ICLOUDPD_AUTO_DELTA", f"{status['account_id']}:{status['library']}")
    monkeypatch.setattr(c, "_index_local_files", lambda *a: pytest.fail("disk walk"))
    monkeypatch.setattr(type(c.scanner), "run", lambda *a, **kw: pytest.fail("full scan"))
    monkeypatch.setattr(c, "start_background_verification", lambda: pytest.fail("hash"))
    monkeypatch.setattr(c.queue, "enqueue", lambda *a: pytest.fail("download"))
    c.adapter.zone_changes = lambda *args: ([], set(), "second", 1)
    c.start_scan(mode="auto")
    assert c.last_scan_run_id == before
    delta(c, orig, "crop")
    with c.session_factory() as s:
        run = s.get(ScanRun, c.last_scan_run_id)
        assert run.coverage_state == "INCREMENTAL"
        assert run.observed_unique_count == 2
        assert len(s.scalars(select(ScanAsset).where(ScanAsset.scan_id == before)).all()) == 2
        cursor = s.get(LibraryCursor, run.library_id)
        assert c.adapter.cursor_store.get(cursor.token_ref) == "crop"
    assert c.edit_preview()["download"] == 1
    assert not c.evaluator.evaluate(c.last_scan_run_id).complete
    assert not c.queue.claim_next()


def write(c, root, version):
    with c.session_factory() as s:
        resource = s.scalar(select(CloudResource).where(CloudResource.version_key == version))
        rid = s.scalar(select(StorageRoot.id).where(StorageRoot.root_path == str(root)))
    c.queue.enqueue([resource.id])
    task, lease = c.queue.claim_next()
    assert c.queue.mark_verifying(task, lease, 4)
    part = root / ".part-test"
    data = b"\xff\xd8\xff" + version.encode()[:1]
    part.write_bytes(data)
    edited.commit(
        c.session_factory,
        rid,
        resource,
        "x-adjusted.jpg",
        part,
        hashlib.sha256(data).hexdigest(),
        task,
        lease,
    )
    assert c.queue.mark_verified(task, lease)


def test_edit_replace_revert_and_restart(setup, monkeypatch):
    c, orig, root = setup
    delta(c, orig, "crop")
    write(c, root, "crop")
    delta(c, orig, "filter")
    assert c.edit_preview()["replace"] == 1
    with monkeypatch.context() as m:
        m.setattr(edited, "_finalize", lambda *a: (_ for _ in ()).throw(RuntimeError("power loss")))
        with pytest.raises(RuntimeError):
            write(c, root, "filter")
    edited.recover_edits(c.session_factory)
    assert (root / "x-adjusted.jpg").read_bytes().endswith(b"f")
    assert next((root / ".icloudpd-history").iterdir()).read_bytes().endswith(b"c")
    with c.session_factory() as s:
        assert len(s.scalars(select(EditCommit).where(EditCommit.state == "CURRENT")).all()) == 1
        assert len(s.scalars(select(LocalFile).where(LocalFile.state == "ACTIVE")).all()) == 1
    delta(c, orig, None)
    assert c.edit_preview()["archive"] == 1
    selected = c.last_scan_run_id
    # Replaying the same state changes nothing: no second run, nothing new to retire.
    delta(c, orig, None)
    assert c.last_scan_run_id == selected
    # A full confirmation that observes nothing new is another run with the same manifest.
    c.adapter.zone_changes = lambda *args: ([], set(), "end", 1)
    c.start_scan(confirmation=True)
    assert selected != c.last_scan_run_id
    assert edited.retire_restored(c.session_factory, selected) == 1
    c.start_sync()
    assert not (root / "x-adjusted.jpg").exists()
    assert len(list((root / ".icloudpd-history").iterdir())) == 2


def test_external_change_stops_replacement(setup):
    c, orig, root = setup
    delta(c, orig, "crop")
    write(c, root, "crop")
    (root / "x-adjusted.jpg").write_bytes(b"user")
    delta(c, orig, "filter")
    with pytest.raises(ValueError, match="modified"):
        write(c, root, "filter")
    assert (root / "x-adjusted.jpg").read_bytes() == b"user"


def test_failed_poll_preserves_durable_checkpoint(setup, tmp_path):
    from backend.app.service.scanning import BaselineRequired

    c, orig, _ = setup
    old = c.last_scan_run_id

    def failure(*args):
        raise TimeoutError

    c.adapter.zone_changes = failure
    with pytest.raises(BaselineRequired):
        c.start_scan(mode="incremental")
    with c.session_factory() as s:
        cursor = s.scalar(select(LibraryCursor))
        assert (
            cursor.run_id == old and SecretStore(tmp_path / "keys").get(cursor.token_ref) == "first"
        )
    assert c.last_scan_run_id == old
    delta(c, orig, "edited")
    assert c.last_scan_run_id != old


def test_cursor_separated_by_account_route_and_scope():
    from backend.app.inventory.incremental import scope_hash

    initial = scope_hash(1, "library", {"owner": "a"}, ["original"], "keep")
    assert initial != scope_hash(2, "library", {"owner": "a"}, ["original"], "keep")
    assert initial != scope_hash(1, "library", {"owner": "b"}, ["original"], "keep")
    assert initial != scope_hash(1, "library", {"owner": "a"}, ["original", "adjusted"], "keep")
    assert initial != scope_hash(1, "library", {"owner": "a"}, ["original"], "update")


def test_shared_quota_and_typed_deletion(monkeypatch):
    from backend.app.adapters.icloud import vendor_gateway as gateway

    records = {
        "quota": {"recordType": "CPLSharedLibraryQuota"},
        "a": {"recordType": "CPLAsset", "deleted": True},
    }
    monkeypatch.setattr(gateway, "_cleanup_library", lambda *args: object())
    monkeypatch.setattr(gateway, "read_changes", lambda *args: (records, "next", 1))
    assert gateway.changed_photos(None, None, {}, "old") == ([], {"a"}, "next", 1)
    del records["a"]["recordType"]
    with pytest.raises(RebuildRequired):
        gateway.changed_photos(None, None, {}, "old")


def test_auto_requires_library_opt_in(setup, monkeypatch):
    c, _, _ = setup
    before = c.last_scan_run_id
    monkeypatch.delenv("ICLOUDPD_AUTO_DELTA")
    c.start_scan(mode="auto")
    assert c.last_scan_run_id != before
    assert c.checkpoint_status()[0]["mode"] == "full"


# ---------- fault injection: T0 catch-up, interruption, restart, isolation ----------


def test_edit_during_full_scan_is_caught_up_from_t0(tmp_path, monkeypatch):
    monkeypatch.setenv("ICLOUDPD_AUTO_DELTA", "*")
    c, fake, orig, root = build(tmp_path)
    enable_edits(c)
    # T0 is read, the full enumeration runs, and only then does the edit show up.
    fake.zone_changes = lambda route, zone, token: (
        ([asset_state(orig, "crop")], set(), "after-edit", 1)
        if token == "first"
        else ([], set(), token, 1)
    )
    c.start_scan(mode="auto")
    with c.session_factory() as s:
        run = s.get(ScanRun, c.last_scan_run_id)
        assert (run.coverage_state, run.observed_unique_count) == ("INCREMENTAL", 2)
        cursor = s.get(LibraryCursor, run.library_id)
        assert fake.cursor_store.get(cursor.token_ref) == "after-edit"
    assert c.edit_preview()["download"] == 1
    assert not c.queue.claim_next()


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError("socket timed out"),
        RateLimitedError(30),
        AuthRequiredError("AUTH_REQUIRED", "session rejected"),
        RebuildRequired(),
    ],
)
def test_failed_catch_up_saves_no_checkpoint(tmp_path, monkeypatch, failure):
    """The token at the end of a partial read must never skip the T0 window."""
    monkeypatch.setenv("ICLOUDPD_AUTO_DELTA", "*")
    c, fake, orig, root = build(tmp_path)
    enable_edits(c)

    def failing(route, zone, token):
        raise failure

    fake.zone_changes = failing
    c.start_scan(mode="auto")
    full = c.last_scan_run_id
    with c.session_factory() as s:
        assert s.get(ScanRun, full).coverage_state == "COMPLETE_OBSERVED"
        assert s.scalar(select(LibraryCursor)) is None
    with pytest.raises(BaselineRequired):
        c.start_scan(mode="incremental")
    assert c.last_scan_run_id == full
    # No checkpoint, so the page says why instead of staying silent.
    status = c.checkpoint_status()
    assert len(status) == 1 and status[0]["mode"] is None
    assert status[0]["fallback"]["reason"].startswith("changes during the full scan")

    fake.zone_changes = lambda *args: ([], set(), "first-next", 1)
    c.start_scan(mode="auto")
    assert c.last_scan_run_id != full
    assert checkpoint(c) == (c.last_scan_run_id, "first-next")


def test_interrupted_delta_replays_from_the_committed_token(setup):
    c, orig, _ = setup
    before = c.last_scan_run_id
    seen = []

    def flaky(route, zone, token):
        seen.append(token)
        if len(seen) == 1:
            raise RateLimitedError(30)
        return [asset_state(orig, "crop")], set(), "crop", 1

    c.adapter.zone_changes = flaky
    with pytest.raises(BaselineRequired):
        c.start_scan(mode="incremental")
    assert seen == ["first"]
    assert checkpoint(c) == (before, "first")
    with c.session_factory() as s:
        assert s.scalar(select(func.count()).select_from(ScanRun).where(ScanRun.id > before)) == 0
        assert s.scalar(select(CloudResource.id).where(CloudResource.version_key == "crop")) is None

    c.start_scan(mode="incremental")
    assert seen == ["first", "first"]
    assert checkpoint(c)[1] == "crop"
    assert c.edit_preview()["download"] == 1


@pytest.mark.parametrize("stage", ["publish", "secret"])
def test_failed_commit_keeps_the_cursor_and_no_stray_secret(setup, monkeypatch, stage):
    from backend.app.inventory import incremental

    c, orig, _ = setup
    before = c.last_scan_run_id
    (ref,) = list(c.adapter.cursor_store._entries)
    c.adapter.zone_changes = lambda *args: ([asset_state(orig, "crop")], set(), "crop", 1)

    def failing(*args, **kwargs):
        raise OSError("no space left on device")

    with monkeypatch.context() as m:
        if stage == "publish":
            m.setattr(incremental, "publish", failing)
        else:
            m.setattr(c.adapter.cursor_store, "set", failing)
        with pytest.raises(BaselineRequired):
            c.start_scan(mode="incremental")
    assert checkpoint(c) == (before, "first")
    assert list(c.adapter.cursor_store._entries) == [ref]
    assert c.last_scan_run_id == before

    c.start_scan(mode="incremental")
    assert checkpoint(c)[1] == "crop"
    assert list(c.adapter.cursor_store._entries) != [ref]
    assert len(c.adapter.cursor_store._entries) == 1


def test_stale_writer_cannot_overwrite_a_newer_checkpoint(setup):
    c, orig, _ = setup

    def racing(route, zone, token):
        # Another process finishes the same window first and advances the checkpoint.
        c.adapter.cursor_store.set("delta-other", "theirs")
        with c.session_factory() as s, s.begin():
            cursor = s.scalar(select(LibraryCursor))
            cursor.token_ref, cursor.run_id, cursor.changes = "delta-other", cursor.run_id, 7
        return [asset_state(orig, "crop")], set(), "mine", 1

    c.adapter.zone_changes = racing
    with pytest.raises(BaselineRequired):
        c.start_scan(mode="incremental")
    assert checkpoint(c)[1] == "theirs"
    assert "delta-other" in c.adapter.cursor_store._entries


def test_restart_and_replay_do_not_duplicate_work(setup):
    c, orig, _ = setup
    delta(c, orig, "crop")
    first = c.last_scan_run_id

    def shape():
        with c.session_factory() as s:
            return (
                s.scalar(select(func.count()).select_from(ScanRun)),
                s.scalar(select(func.count()).select_from(ScanAssetResource)),
                s.get(ScanRun, first).manifest_digest,
            )

    before = shape()
    # A restarted process reads the stored token; the zone answers with the same records.
    seen = []
    c.adapter.zone_changes = lambda route, zone, token: (
        seen.append(token) or ([asset_state(orig, "crop")], set(), "crop-again", 1)
    )
    c.start_scan(mode="auto")
    assert seen == ["crop"]
    assert c.last_scan_run_id == first
    assert checkpoint(c)[1] == "crop-again"
    assert shape() == before
    assert c.edit_preview()["download"] == 1


@pytest.mark.parametrize("change", ["policy", "sizes", "age"])
def test_policy_scope_or_age_invalidates_the_checkpoint(setup, change):
    c, orig, _ = setup
    before = c.last_scan_run_id
    with c.session_factory() as s, s.begin():
        if change == "policy":
            s.get(Setting, f"edited_policy:{c.account_id}").value = "keep"
        elif change == "age":
            cursor = s.get(LibraryCursor, s.get(ScanRun, before).library_id)
            cursor.full_at = datetime.now(UTC) - timedelta(days=8)
    if change == "sizes":
        c.adapter._config_sizes = lambda: {"original"}
    with pytest.raises(BaselineRequired):
        c.start_scan(mode="incremental")
    assert checkpoint(c)[0] == before

    # Automatic mode rebuilds the baseline from a full enumeration.
    quiet(c)
    c.start_scan(mode="auto")
    assert c.last_scan_run_id != before
    assert c.checkpoint_status()[0]["mode"] == "full"
    delta(c, orig, "crop")
    assert checkpoint(c) == (c.last_scan_run_id, "crop")


def test_each_library_keeps_its_own_checkpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("ICLOUDPD_AUTO_DELTA", "*")
    c, fake, orig, root = build(tmp_path)
    enable_edits(c)
    shared = FakeAssetSpec("s1", resources=[FakeResourceSpec("shared:orig", "v9")])
    fake.shared_libraries = {"Family": [shared]}
    c.set_scope_config(c.account_id, {"personal_mode": "all", "shared_libraries": ["Family"]})
    fake.zone_checkpoint = lambda route: ({"id": route}, "t0/" + route)
    reads = []

    def zone_changes(route, zone, token):
        reads.append((route, zone, token))
        return [], set(), "t1/" + route, 1

    fake.zone_changes = zone_changes
    c.start_scan(mode="auto")
    with c.session_factory() as s:
        stored = {
            lib.external_library_id: (cur.run_id, fake.cursor_store.get(cur.token_ref))
            for cur, lib in s.execute(
                select(LibraryCursor, Library).join(Library, Library.id == LibraryCursor.library_id)
            )
        }
    personal, family = stored["primary-library"], stored["shared-lib:Family"]
    assert (personal[1], family[1]) == ("t1/library", "t1/shared-lib:Family")
    assert personal[0] != family[0]
    # Each request carries its own route's zone and token: never the other library's.
    assert [(r, z["id"], t) for r, z, t in reads] == [
        ("library", "library", "t0/library"),
        ("shared-lib:Family", "shared-lib:Family", "t0/shared-lib:Family"),
    ]

    def shared_edit(route, zone, token):
        reads.append((route, zone, token))
        if route == "shared-lib:Family":
            asset = replace(fake._asset_dto(shared), confirmed_unedited=False)
            return [asset], set(), "t2/" + route, 1
        return [], set(), token, 1

    fake.zone_changes = shared_edit
    c.start_scan(mode="auto")
    assert checkpoint(c) == personal
    with c.session_factory() as s:
        family_cursor = s.scalar(
            select(LibraryCursor)
            .join(Library, Library.id == LibraryCursor.library_id)
            .where(Library.external_library_id == "shared-lib:Family")
        )
        assert family_cursor.run_id != family[0]
        assert fake.cursor_store.get(family_cursor.token_ref) == "t2/shared-lib:Family"
    assert [(r, z["id"], t) for r, z, t in reads][-2:] == [
        ("library", "library", "t1/library"),
        ("shared-lib:Family", "shared-lib:Family", "t1/shared-lib:Family"),
    ]


@pytest.mark.parametrize("mode", ["incremental", "auto"])
def test_rejected_session_waits_for_login_and_keeps_the_checkpoint(setup, mode):
    c, orig, _ = setup
    before = c.last_scan_run_id
    seen = []

    def rejected(route, zone, token):
        seen.append(token)
        raise AuthRequiredError("AUTH_REQUIRED", "session rejected")

    c.adapter.zone_changes = rejected
    if mode == "incremental":
        # Not "baseline missing": the caller learns that login is what is needed.
        with pytest.raises(AuthRequiredError):
            c.start_scan(mode="incremental")
        assert c.last_scan_run_id == before
    else:
        c.start_scan(mode="auto")
        assert c.checkpoint_status()[0]["mode"] == "full"
    assert set(seen) == {"first"}
    assert checkpoint(c)[1] == "first"
    quiet(c)
    c.start_scan(mode="auto" if mode == "auto" else "incremental")
    delta(c, orig, "crop")
    assert checkpoint(c)[1] == "crop"


# ---------- superseded edit versions and cloud removal ----------


def test_superseded_edit_tasks_are_withdrawn_not_retried(setup):
    c, orig, root = setup
    delta(c, orig, "crop")
    (stale,) = c.queue.enqueue([resource_id(c, "crop")])
    delta(c, orig, "filter")
    assert task_state(c, stale) == "CANCELLED"
    assert {k: c.edit_preview()[k] for k in ("download", "replace", "archive")} == {
        "download": 1,
        "replace": 0,
        "archive": 0,
    }

    # A claimed task is withdrawn before a single byte is fetched.
    (pending,) = c.queue.enqueue([resource_id(c, "filter")])
    task, lease = c.queue.claim_next()
    assert task == pending
    delta(c, orig, None)
    result = c.downloader.execute(task, lease)
    assert result.final_state == "CANCELLED"
    assert c.adapter.observed_download_chunks == []
    assert task_state(c, task) == "CANCELLED"
    assert [p.name for p in root.iterdir()] == []

    # Failures left by an older version are withdrawn on the next explicit backup.
    with c.session_factory() as s, s.begin():
        s.get(SyncTask, stale).state = "FAILED"
    c.start_sync()
    assert task_state(c, stale) == "CANCELLED"
    report = c.evaluator.evaluate(c.last_scan_run_id, confirmation_run_id=None)
    # Only the two never-downloaded originals are outstanding.
    assert (report.unresolved_tasks, report.failed_tasks) == (2, 0)
    with c.session_factory() as s:
        waiting = [
            s.get(CloudResource, t.resource_id).version_key
            for t in s.scalars(select(SyncTask).where(SyncTask.state != "CANCELLED"))
        ]
    assert len(waiting) == 2 and set(waiting) == {"v1"}


def test_edit_superseded_after_download_is_cancelled_not_retried(setup, monkeypatch):
    c, orig, root = setup
    delta(c, orig, "filter")
    cloud_edit(c, orig, "filter")
    monkeypatch.setattr(
        edited,
        "commit",
        lambda *args: (_ for _ in ()).throw(edited.EditSuperseded("edit superseded")),
    )
    (task,) = c.queue.enqueue([resource_id(c, "filter")])
    assert c.worker.run_once() == "CANCELLED"
    assert task_state(c, task) == "CANCELLED"
    # The downloaded bytes were discarded, not retried and not published.
    assert [p.name for p in root.iterdir()] == []


def test_commit_refuses_a_version_that_was_replaced_mid_flight(setup):
    c, orig, root = setup
    delta(c, orig, "filter")
    resource = resource_id(c, "filter")
    c.queue.enqueue([resource])
    task, lease = c.queue.claim_next()
    assert c.queue.mark_verifying(task, lease, 4)
    part = root / ".part-mid"
    part.write_bytes(b"\xff\xd8\xff" + b"f")
    delta(c, orig, "final")
    assert task_state(c, task) == "VERIFYING"
    with c.session_factory() as s:
        r = s.get(CloudResource, resource)
        rid = s.scalar(select(StorageRoot.id).where(StorageRoot.root_path == str(root)))
    with pytest.raises(edited.EditSuperseded):
        edited.commit(c.session_factory, rid, r, "x-adjusted.jpg", part, "0" * 64, task, lease)
    assert not (root / "x-adjusted.jpg").exists()


def test_cloud_deletion_keeps_the_local_copy_and_queues_nothing(setup):
    c, orig, root = setup
    original = resource_id(c, "v1")
    (task,) = c.queue.enqueue([original])
    assert c.worker.run_once() == "VERIFIED"
    (copy,) = [p for p in root.iterdir() if p.is_file()]
    before = copy.read_bytes()

    c.adapter.zone_changes = lambda *args: ([], {"a"}, "gone", 1)
    c.start_scan(mode="incremental")
    assert checkpoint(c)[1] == "gone"
    assert copy.read_bytes() == before
    with c.session_factory() as s:
        assert [f.state for f in s.scalars(select(LocalFile))] == ["ACTIVE"]
        names = s.scalars(
            select(CloudAsset.external_asset_id)
            .join(ScanAsset, ScanAsset.asset_id == CloudAsset.id)
            .where(ScanAsset.scan_id == c.last_scan_run_id)
        ).all()
    assert names == ["b"]
    assert not c.queue.claim_next()
    assert original not in c.reconciler.build_plan(c.last_scan_run_id).task_resource_ids

    # Back out of Recently Deleted: membership returns, the verified copy is reused.
    delta(c, orig, None)
    assert original not in c.reconciler.build_plan(c.last_scan_run_id).task_resource_ids
    assert copy.read_bytes() == before


# ---------- confirmation, completion and cleanup eligibility ----------


def test_quiet_confirmation_confirms_once_and_a_delta_withdraws_it(setup):
    from backend.app.service import cleanup

    c, orig, root = setup
    cloud_edit(c, orig, None)
    quiet(c)
    c.start_scan(confirmation=True)
    confirmed = c.confirmation_run_id
    assert confirmed is not None and confirmed != c.last_scan_run_id
    with c.session_factory() as s:
        assert set(cleanup._snapshots(c, s, c.account_id)) == {confirmed}
        asset_id = s.scalar(select(CloudAsset.id).where(CloudAsset.external_asset_id == "a"))
        assert c.evaluator.evaluate(c.last_scan_run_id, confirmation_run_id=confirmed).coverage_ok

    delta(c, orig, "crop")
    assert c.confirmation_run_id is None
    with c.session_factory() as s:
        assert cleanup._snapshots(c, s, c.account_id) == {}
        assert s.get(ScanRun, c.last_scan_run_id).coverage_state == "INCREMENTAL"
    with pytest.raises(cleanup.CleanupError, match="Refresh the inventory"):
        cleanup.remove_asset(c, c.account_id, confirmed, asset_id, resource_id(c, "v1"))
    # The earlier confirmation no longer matches: it described another manifest.
    evaluation = c.evaluator.evaluate(c.last_scan_run_id, confirmation_run_id=confirmed)
    assert not evaluation.complete and evaluation.coverage_ok is False

    # A change that lands while the confirmation runs keeps the library unconfirmed.
    c.adapter.zone_changes = lambda *args: ([asset_state(orig, "crop")], set(), "late", 1)
    c.start_scan(confirmation=True)
    assert c.confirmation_run_id is None
    cloud_edit(c, orig, "crop")
    quiet(c)
    c.start_scan(confirmation=True)
    assert c.confirmation_run_id == c.last_scan_run_id
    with c.session_factory() as s:
        assert set(cleanup._snapshots(c, s, c.account_id)) == {c.last_scan_run_id}


def test_metadata_only_delta_creates_no_run_and_keeps_the_confirmation(setup, monkeypatch):
    c, orig, root = setup
    delta(c, orig, "crop")
    write(c, root, "crop")
    cloud_edit(c, orig, "crop")
    quiet(c)
    c.start_scan(confirmation=True)
    full = c.last_scan_run_id
    monkeypatch.setattr(c, "_index_local_files", lambda *a: pytest.fail("disk walk"))

    def shape():
        with c.session_factory() as s:
            return (
                s.scalar(select(func.count()).select_from(ScanRun)),
                s.scalar(select(func.count()).select_from(ScanAssetResource)),
                s.scalar(select(func.count()).select_from(ScanAsset)),
            )

    before = shape()
    delta(c, orig, "crop")  # a favourite toggled: same asset, same resources
    assert c.last_scan_run_id == full and c.confirmation_run_id == full
    assert checkpoint(c) == (full, "crop")
    assert shape() == before
    assert {k: c.edit_preview()[k] for k in ("download", "replace", "archive")} == {
        "download": 0,
        "replace": 0,
        "archive": 0,
    }
    assert not c.queue.claim_next()
    # Only the two originals were never backed up; the edit on disk is still current.
    assert resource_id(c, "crop") not in c.reconciler.build_plan(full).task_resource_ids


@pytest.mark.parametrize(
    "change",
    ["new-asset", "new-version", "removed-resource", "restore-evidence", "expected-roles"],
)
def test_any_backup_relevant_difference_still_creates_a_run(setup, change):
    """The shortcut is only for records whose backup meaning is unchanged."""
    c, orig, root = setup
    delta(c, orig, "crop")
    cloud_edit(c, orig, "crop")
    quiet(c)
    c.start_scan(confirmation=True)
    confirmed = c.last_scan_run_id
    asset = asset_state(orig, "crop")
    if change == "new-asset":
        asset = AssetDTO("c", MediaType.IMAGE, (orig.to_dto(),))
    elif change == "new-version":
        asset = asset_state(orig, "filter")
    elif change == "removed-resource":
        asset = asset_state(orig, None)
    elif change == "restore-evidence":
        asset = replace(asset, confirmed_unedited=True)
    else:
        asset = replace(asset, expected_resource_roles=("original_image", "live_motion"))
    c.adapter.zone_changes = lambda *args: ([asset], set(), "next", 1)
    c.start_scan(mode="incremental")
    assert c.last_scan_run_id != confirmed
    assert c.confirmation_run_id is None
    assert checkpoint(c)[1] == "next"


def test_change_tokens_nobody_references_are_forgotten_on_the_next_scan(setup):

    c, orig, _ = setup
    store = c.adapter.cursor_store
    (live,) = [n for n in store.names() if n.startswith("delta-")]
    # Left behind by a crash after the commit but before the cleanup.
    store.set("delta-orphan", "TOKEN-ORPHAN-1")
    store.set("apple-id-password", "not-a-token")

    quiet(c)
    c.start_scan(mode="auto")
    assert sorted(store.names()) == ["apple-id-password", live]
    assert store.get(live) == checkpoint(c)[1]
    delta(c, orig, "crop")
    (current,) = [n for n in store.names() if n.startswith("delta-")]
    assert store.get(current) == "crop"
    assert store.get("delta-orphan") is None


def test_removing_an_account_in_dependency_order_leaves_nothing_behind(setup):
    """No screen removes an account yet. With foreign keys on, this is the order that works."""
    from sqlalchemy import text

    from backend.app.downloads import reports
    from backend.app.inventory.incremental import prune_cursor_secrets
    from backend.app.persistence.models import Base

    c, orig, root = setup
    aid = c.account_id
    delta(c, orig, "crop")
    write(c, root, "crop")
    c.queue.enqueue([resource_id(c, "v1")])
    report = reports.begin(c.session_factory, "manual", "full")
    reports.run(c.scrub, c.session_factory, report)

    resources = "SELECT id FROM cloud_resource WHERE library_id IN (SELECT id FROM library WHERE account_id = :a)"
    scans = "SELECT id FROM scan_run WHERE library_id IN (SELECT id FROM library WHERE account_id = :a)"
    tasks = f"SELECT id FROM sync_task WHERE resource_id IN ({resources})"
    for statement in (
        f"DELETE FROM task_attempt WHERE task_id IN ({tasks})",
        f"DELETE FROM verification_finding WHERE account_id = :a OR task_id IN ({tasks})",
        f"DELETE FROM sync_task WHERE id IN ({tasks})",
        f"DELETE FROM edit_commit WHERE resource_id IN ({resources})",
        f"DELETE FROM local_file WHERE resource_id IN ({resources})",
        "DELETE FROM cleanup_claim WHERE asset_id IN (SELECT id FROM cloud_asset WHERE library_id IN"
        " (SELECT id FROM library WHERE account_id = :a))",
        "DELETE FROM library_cursor WHERE library_id IN (SELECT id FROM library WHERE account_id = :a)",
        f"DELETE FROM scan_asset_resource WHERE scan_id IN ({scans})",
        f"DELETE FROM scan_asset WHERE scan_id IN ({scans})",
        f"DELETE FROM unedited_asset WHERE scan_id IN ({scans})",
        f"DELETE FROM scan_page WHERE run_id IN ({scans})",
        f"DELETE FROM scan_run WHERE id IN ({scans})",
        f"DELETE FROM cloud_resource WHERE id IN ({resources})",
        "DELETE FROM cloud_asset WHERE library_id IN (SELECT id FROM library WHERE account_id = :a)",
        "DELETE FROM library WHERE account_id = :a",
        "DELETE FROM settings WHERE key = 'edited_policy:' || :a",
        "DELETE FROM account WHERE id = :a",
    ):
        with c.session_factory() as s, s.begin():
            s.execute(text(statement), {"a": aid})

    with c.session_factory() as s:
        assert s.execute(text("PRAGMA foreign_key_check")).all() == []
        left = {
            t.name: s.scalar(select(func.count()).select_from(t))
            for t in Base.metadata.sorted_tables
            if s.scalar(select(func.count()).select_from(t))
        }
    # The verification run itself is account-independent; its findings are gone.
    assert set(left) == {"storage_root", "settings", "verification_run"}
    assert s.scalar(select(Setting.key).where(Setting.key == f"edited_policy:{aid}")) is None

    # Files and history are not the database's to delete; the token is forgotten with the cursor.
    assert (root / "x-adjusted.jpg").is_file()
    assert [n for n in c.adapter.cursor_store.names() if n.startswith("delta-")]
    assert prune_cursor_secrets(c.session_factory, c.adapter.cursor_store) == 1
    assert [n for n in c.adapter.cursor_store.names() if n.startswith("delta-")] == []


def test_history_pruning_reclaims_old_manifests_and_keeps_the_current_one(setup):
    """Each run keeps a full copy of the manifest; old copies must actually go."""
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import text

    from backend.app.persistence.models import ScanAsset, ScanAssetResource
    from backend.app.scheduler.scheduler import BackupScheduler

    c, orig, root = setup
    delta(c, orig, "crop")
    delta(c, orig, "filter")
    current = c.last_scan_run_id
    with c.session_factory() as s, s.begin():
        ages = {run.id: 400 if run.id != current else 0 for run in s.scalars(select(ScanRun))}
        for run_id, age in ages.items():
            s.get(ScanRun, run_id).started_at = datetime.now(UTC) - timedelta(days=age)

    BackupScheduler(c, settings_source=lambda container: {})._prune_history()

    with c.session_factory() as s:
        assert [r.id for r in s.scalars(select(ScanRun))] == [current]
        assert s.get(ScanRun, current).previous_run_id is None
        assert {scan_id for (scan_id,) in s.execute(select(ScanAsset.scan_id))} == {current}
        assert {scan_id for (scan_id,) in s.execute(select(ScanAssetResource.scan_id))} == {current}
        assert s.execute(text("PRAGMA foreign_key_check")).all() == []
        assert s.get(LibraryCursor, s.get(ScanRun, current).library_id).run_id == current
    # The checkpoint still works on what is left.
    delta(c, orig, "final")
    assert checkpoint(c)[1] == "final"


def test_the_reason_for_a_full_fallback_is_kept_until_a_delta_succeeds(setup):
    c, orig, _ = setup
    seen = []

    def unreadable(route, zone, token):
        seen.append(token)
        raise RebuildRequired("record of type CPLQuery is not an asset")

    c.adapter.zone_changes = unreadable
    with pytest.raises(BaselineRequired):
        c.start_scan(mode="incremental")
    note = c.checkpoint_status()[0]["fallback"]
    assert (note["reason"], note["count"]) == ("record of type CPLQuery is not an asset", 1)
    assert checkpoint(c)[1] == "first"  # the checkpoint itself is untouched

    # Automatic mode rebuilds from a full scan and still cannot catch up.
    cloud_edit(c, orig, None)
    c.start_scan(mode="auto")
    note = c.checkpoint_status()[0]["fallback"]
    # Counted twice in one automatic scan: the delta attempt and the catch-up after it.
    assert note["count"] == 3 and note["reason"].startswith("changes during the full scan")
    assert checkpoint(c)[1] == "first"

    # The next full scan catches up cleanly: the note goes away.
    c.adapter.zone_changes = lambda *args: ([asset_state(orig, "crop")], set(), "crop", 1)
    c.start_scan(mode="auto")
    assert c.checkpoint_status()[0]["fallback"] is None
    assert checkpoint(c)[1] == "crop"


def tick(c, sizes):
    """What the page saves: the box for "adjusted" on or off, nothing else."""
    from backend.app.domain.photo_size import photo_size_setting_key

    with c.session_factory() as s, s.begin():
        s.merge(
            Setting(key=photo_size_setting_key(c.account_id), value=json.dumps(sizes))
        )
        row = s.get(Setting, f"edited_policy:{c.account_id}")
        if row is None:
            s.add(Setting(key=f"edited_policy:{c.account_id}", value="keep" if "adjusted" in sizes else "original"))
        else:
            row.value = "keep" if "adjusted" in sizes else "original"


def test_ticking_the_box_backs_up_each_edition_as_its_own_file(tmp_path, monkeypatch):
    monkeypatch.setenv("ICLOUDPD_AUTO_DELTA", "*")
    c, fake, orig, root = build(tmp_path)
    tick(c, ["original", "adjusted"])
    c.start_scan(mode="auto")
    c.queue.enqueue([resource_id(c, "v1")])
    assert c.worker.run_once() == "VERIFIED"
    original = root / "original.jpg"
    before = original.read_bytes()

    for version in ("crop", "filter"):
        delta(c, orig, version)
        preview = c.edit_preview()
        assert (preview["download"], preview["replace"], preview["archive"]) == (1, 0, 0)
        write(c, root, version)

    editions = sorted(p.name for p in root.iterdir() if p.is_file() and p != original)
    assert len(editions) == 2 and all(n.startswith("x-adjusted-") for n in editions)
    assert original.read_bytes() == before  # the original is never touched
    assert not (root / ".icloudpd-history").exists()  # nothing was replaced, so nothing archived
    with c.session_factory() as s:
        assert [state for (state,) in s.execute(select(EditCommit.state).order_by(EditCommit.id))] == [
            "CURRENT", "CURRENT",
        ]

    # Unticking withdraws edited copies from the backup; the files already there stay.
    # The policy is part of the checkpoint's fingerprint, so this scan is a full one.
    tick(c, ["original"])
    cloud_edit(c, orig, "final")
    quiet(c)  # the zone has nothing more to say
    c.start_scan(mode="auto")
    assert {k: c.edit_preview()[k] for k in ("download", "replace", "archive")} == {
        "download": 0, "replace": 0, "archive": 0,
    }
    with c.session_factory() as s:
        required = s.execute(
            select(CloudResource.version_key, ScanAssetResource.required)
            .join(CloudResource, CloudResource.id == ScanAssetResource.resource_id)
            .where(ScanAssetResource.scan_id == c.last_scan_run_id)
        ).all()
    assert all(required_flag == (version == "v1") for version, required_flag in required)
    assert sorted(p.name for p in root.iterdir() if p.is_file()) == sorted(
        [*editions, original.name]
    )


def test_an_account_that_never_saved_anything_follows_the_default_box(tmp_path, monkeypatch):
    """Default sizes include "adjusted", so edited copies are backed up from the first scan on."""
    monkeypatch.setenv("ICLOUDPD_AUTO_DELTA", "*")
    c, fake, orig, root = build(tmp_path)
    assert c.edited_policy(c.account_id) == "keep"
    c.start_scan(mode="auto")
    delta(c, orig, "crop")
    assert c.edit_preview()["download"] == 1
    write(c, root, "crop")
    assert len([p for p in root.iterdir() if p.is_file()]) == 1
