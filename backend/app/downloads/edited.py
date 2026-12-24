"""Version-fenced publication of adjusted assets. Historical copies are never deleted."""

import errno
import hashlib
import logging
import os
import shutil
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select, text, update

from backend.app.domain.enums import SyncTaskState
from backend.app.domain.path_policy import validate_relative_path
from backend.app.persistence.models import (
    CloudResource,
    EditCommit,
    Library,
    LocalFile,
    ScanAssetResource,
    ScanRun,
    Setting,
    StorageRoot,
    SyncTask,
)

publication_lock = threading.RLock()
logger = logging.getLogger(__name__)

# Errno values meaning "this volume has no hard links" rather than a real failure.
_LINK_UNSUPPORTED = frozenset(
    {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV, errno.ENOSYS, errno.EMLINK}
)

# Queued work in these states has not produced a file and can still be withdrawn.
_WAITING_TASK_STATES = (
    SyncTaskState.PENDING.value,
    SyncTaskState.RETRY_WAIT.value,
    SyncTaskState.AUTH_REQUIRED.value,
    SyncTaskState.FAILED.value,
)


class EditSuperseded(ValueError):
    """The projection no longer names this edit version, so its work is obsolete."""


def _digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _path(root, relative):
    path = validate_relative_path(root, relative)
    if (
        Path(relative).is_absolute()
        or path != root.resolve() / relative
        or (root / relative).is_symlink()
    ):
        raise ValueError("unsafe edit path")
    return path


def current_edits(s, library_id):
    """Adjusted resources the newest complete run still requires: slot key → resource.

    None when the library has no complete run: callers must not infer anything.
    """
    latest = s.scalar(
        select(ScanRun)
        .where(ScanRun.library_id == library_id)
        .order_by(ScanRun.id.desc())
        .limit(1)
    )
    if not latest or latest.state != "COMPLETE":
        return None
    return dict(
        s.execute(
            select(CloudResource.external_resource_key, CloudResource.id)
            .join(ScanAssetResource, ScanAssetResource.resource_id == CloudResource.id)
            .where(
                ScanAssetResource.scan_id == latest.id,
                ScanAssetResource.required.is_(True),
                CloudResource.external_resource_key.endswith(":adjusted"),
            )
        ).all()
    )


def is_current_edit(s, resource):
    """False only on positive evidence that another version (or a restore) took the slot."""
    current = current_edits(s, resource.library_id)
    return current is None or current.get(resource.external_resource_key) == resource.id


def cancel_superseded_edits(factory, library_id):
    """Withdraw queued downloads of edit versions the projection has replaced.

    Left alone they re-download obsolete bytes, fail at commit and end as FAILED
    tasks that never let the library report a complete backup. Files already on
    disk are untouched: their history is handled at publication.
    """
    with publication_lock, factory() as s, s.begin():
        current = current_edits(s, library_id)
        if current is None:
            return 0
        rows = s.execute(
            select(SyncTask.id, CloudResource.external_resource_key, CloudResource.id)
            .join(CloudResource, CloudResource.id == SyncTask.resource_id)
            .where(
                CloudResource.library_id == library_id,
                CloudResource.external_resource_key.endswith(":adjusted"),
                SyncTask.state.in_(_WAITING_TASK_STATES),
            )
        ).all()
        stale = [tid for tid, key, rid in rows if current.get(key) != rid]
        if not stale:
            return 0
        s.execute(
            update(SyncTask)
            .where(SyncTask.id.in_(stale), SyncTask.lease_token.is_(None))
            .values(state=SyncTaskState.CANCELLED.value, next_attempt_at=None)
        )
        return len(stale)


def effective_policy(s, account_id):
    """How edited copies are backed up for an account.

    The "adjusted" checkbox decides whether they are backed up at all. When it is
    on, every edition is stored as its own file and nothing existing is replaced.
    A stored row refines that: "original" turns edited copies off even if the box
    is checked, "update" (set through the API only) replaces a managed copy and
    keeps the previous edition in the history folder.
    """
    row = s.get(Setting, f"edited_policy:{account_id}")
    if row is not None and row.value in ("original", "keep", "update"):
        return row.value
    from backend.app.domain.photo_size import (
        LEGACY_GLOBAL_KEY,
        photo_size_setting_key,
        photo_sizes_from_settings_row,
    )

    sizes = s.get(Setting, photo_size_setting_key(account_id)) or s.get(Setting, LEGACY_GLOBAL_KEY)
    enabled = "adjusted" in photo_sizes_from_settings_row(sizes.value if sizes else None)
    return "keep" if enabled else "original"


def _policy(s, r):
    lib = s.get(Library, r.library_id)
    policy = effective_policy(s, lib.account_id)
    if policy == "original":
        raise ValueError("edit policy or scan changed")
    current = current_edits(s, r.library_id)
    if current is None:
        raise ValueError("edit policy or scan changed")
    if current.get(r.external_resource_key) != r.id:
        raise EditSuperseded("edit superseded")
    return policy


def _managed(s, root_id, r):
    return s.scalar(
        select(EditCommit)
        .join(CloudResource, EditCommit.resource_id == CloudResource.id)
        .where(
            CloudResource.library_id == r.library_id,
            CloudResource.external_resource_key == r.external_resource_key,
            EditCommit.root_id == root_id,
            EditCommit.state == "CURRENT",
        )
        .order_by(EditCommit.id.desc())
        .limit(1)
    )


def _finalize(s, j):
    old = s.get(EditCommit, j.old_id) if j.old_id else None
    lf = s.scalar(
        select(LocalFile).where(
            LocalFile.storage_root_id == j.root_id, LocalFile.relative_path == j.relative_path
        )
    )
    if old:
        if j.archive:
            if not lf or lf.resource_id != old.resource_id or lf.sha256 != old.digest:
                raise ValueError("edit ownership changed")
            old.state = "ARCHIVED"
            lf.relative_path = j.archive
            lf.state = "ARCHIVED"
        else:
            # The copy that lived here had already been quarantined by a scrub.
            old.state = "SUPERSEDED"
        s.flush()
    elif lf:
        raise ValueError("destination already owned")
    s.add(
        LocalFile(
            storage_root_id=j.root_id,
            resource_id=j.resource_id,
            relative_path=j.relative_path,
            size_bytes=j.size,
            sha256=j.digest,
            state="ACTIVE",
            verify_level="TRANSFER_VERIFIED",
            verified_at=datetime.now(UTC),
        )
    )
    j.state = "CURRENT"


def _sync_dir(path):
    """Flush a directory entry where the volume supports it.

    A volume that rejects directory fsync must not abort a publication halfway:
    the PREPARED journal already makes the remaining stages recoverable.
    """
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        logger.warning("directory flush not supported on this volume")
    finally:
        os.close(fd)


def _keep(root, source, digest, archive):
    """Put a recoverable copy of ``source`` at ``archive``. Returns (path, linked).

    A hard link shares the old inode: no extra space and exactly the old bytes.
    Volumes without hard links get a copied and re-hashed file instead.
    """
    copy = _path(root, archive)
    copy.parent.mkdir(exist_ok=True)
    linked = True
    try:
        os.link(source, copy)
    except OSError as exc:
        if exc.errno not in _LINK_UNSUPPORTED:
            raise
        linked = False
    if not linked:
        try:
            with source.open("rb") as src, copy.open("xb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
                dst.flush()
                os.fsync(dst.fileno())
            if _digest(copy) != digest:
                raise ValueError("history copy does not match the archived version")
        except BaseException:
            copy.unlink(missing_ok=True)
            raise
    _sync_dir(copy.parent)
    return copy, linked


def _publish_new(part, path):
    """Link the finished part to its name without ever replacing an existing file."""
    try:
        os.link(part, path)
    except FileExistsError:
        raise ValueError("edit path conflict") from None
    except OSError as exc:
        if exc.errno not in _LINK_UNSUPPORTED:
            raise
        if path.exists() or path.is_symlink():
            raise ValueError("edit path conflict") from None
        os.replace(part, path)
        return
    part.unlink()


def _extension(part, role):
    with part.open("rb") as f:
        head = f.read(32)
    if role == "edited_image":
        if head.startswith(b"\xff\xd8\xff"):
            return ".jpg"
        if head.startswith(b"\x89PNG\r\n\x1a\n"):
            return ".png"
        if head[4:8] == b"ftyp" and head[8:12] in (b"heic", b"heix", b"mif1", b"hevc"):
            return ".heic"
    elif role == "edited_video" and head[4:8] == b"ftyp":
        return ".mov" if head[8:12] == b"qt  " else ".mp4"
    raise ValueError("unrecognized edited media")


def commit(factory, root_id, resource, relative, part, digest, task_id, lease):
    """Publish ``part`` as the current edited copy of ``resource``.

    Stages, each crash-recoverable from the PREPARED journal:
      1. Prove the managed file is still ours and keep a recoverable copy of it.
      2. Under the task lease, replace (or link) the file and record the mapping.
    Nothing outside the managed path and the history directory is ever written.
    """
    ext = _extension(part, resource.role)
    with publication_lock:
        with factory() as s, s.begin():
            root = Path(s.get(StorageRoot, root_id).root_path)
            mode = _policy(s, resource)
            old = _managed(s, root_id, resource) if mode == "update" else None
            published = s.scalar(
                select(EditCommit)
                .where(
                    EditCommit.root_id == root_id,
                    EditCommit.resource_id == resource.id,
                    EditCommit.state == "CURRENT",
                )
                .order_by(EditCommit.id.desc())
                .limit(1)
            )
            if (
                published
                and published.digest == digest
                and _path(root, published.relative_path).is_file()
                and _digest(_path(root, published.relative_path)) == digest
            ):
                # This exact version is already in place. A replayed task must not
                # archive the file onto itself or collide with its own name.
                return
            archive = None
            copy = linked = old_stat = None
            if old and Path(old.relative_path).suffix.lower() == ext:
                relative = old.relative_path
                path = _path(root, relative)
                owner = s.scalar(
                    select(LocalFile).where(
                        LocalFile.storage_root_id == root_id, LocalFile.relative_path == relative
                    )
                )
                if path.is_file() and _digest(path) == old.digest:
                    if old.digest == digest:
                        # Already published. A replayed task must not archive the file onto itself.
                        return
                    if (
                        not owner
                        or owner.resource_id != old.resource_id
                        or owner.sha256 != old.digest
                    ):
                        raise ValueError("edit ownership changed")
                    copy, linked = _keep(
                        root, path, old.digest, f".icloudpd-history/{uuid.uuid4().hex}{ext}"
                    )
                    archive = str(copy.relative_to(root.resolve()))
                    old_stat = path.stat()
                else:
                    # Only a scrub may have removed it. Anything else at that path
                    # (an edited or replaced file, a symlink) is not ours to overwrite.
                    quarantined = s.scalar(
                        select(LocalFile.id).where(
                            LocalFile.storage_root_id == root_id,
                            LocalFile.resource_id == old.resource_id,
                            LocalFile.state == "QUARANTINED",
                        )
                    )
                    if path.exists() or path.is_symlink() or not quarantined:
                        raise ValueError("local edit modified or missing")
            else:
                old = None
                name = Path(relative).with_suffix(ext)
                if (
                    mode == "keep"
                    or _path(root, str(name)).exists()
                    or _path(root, str(name)).is_symlink()
                    or s.scalar(
                        select(LocalFile.id).where(
                            LocalFile.storage_root_id == root_id,
                            LocalFile.relative_path == str(name),
                        )
                    )
                ):
                    # Another asset (or the user) already owns this name: keep both.
                    name = name.with_name(f"{name.stem}-{resource.id}{ext}")
                relative = str(name)
                path = _path(root, relative)
                if path.exists() or path.is_symlink() or s.scalar(
                    select(LocalFile.id).where(
                        LocalFile.storage_root_id == root_id, LocalFile.relative_path == relative
                    )
                ):
                    raise ValueError("edit path conflict")
            j = EditCommit(
                root_id=root_id,
                resource_id=resource.id,
                relative_path=relative,
                digest=digest,
                size=part.stat().st_size,
                old_id=old.id if old else None,
                archive=archive,
                state="PREPARED",
            )
            s.add(j)
            s.flush()
            jid = j.id
        with part.open("rb") as f:
            os.fsync(f.fileno())
        with factory() as s:
            s.execute(text("BEGIN IMMEDIATE"))
            task = s.get(SyncTask, task_id)
            if (
                task.lease_token != lease
                or task.state != "VERIFYING"
                or task.lease_until <= datetime.now(UTC)
                or _policy(s, resource) != mode
            ):
                raise ValueError("stale task")
            if archive:
                # Re-check the exact file that was archived a moment ago.
                if (
                    path.is_symlink()
                    or path.stat().st_ctime_ns != old_stat.st_ctime_ns
                    or (linked and not path.samefile(copy))
                ):
                    raise ValueError("target changed")
                os.replace(part, path)
            else:
                _publish_new(part, path)
            _sync_dir(path.parent)
            _finalize(s, s.get(EditCommit, jid))
            s.commit()


def recover_edits(factory):
    with publication_lock, factory() as s, s.begin():
        for j in s.scalars(
            select(EditCommit).where(EditCommit.state == "PREPARED").order_by(EditCommit.id)
        ):
            root = Path(s.get(StorageRoot, j.root_id).root_path)
            try:
                path = _path(root, j.relative_path)
                if path.is_file() and _digest(path) == j.digest:
                    if j.archive and _digest(_path(root, j.archive)) != s.get(
                        EditCommit, j.old_id
                    ).digest:
                        raise ValueError
                    _finalize(s, j)
                else:
                    j.state = "INTERRUPTED"
            except (OSError, ValueError):
                j.state = "CONFLICT"


def edit_actions(s, run_id, *, archive_only=False):
    """Use indexed joins; never infer a revert merely because an asset disappeared."""
    from backend.app.persistence.models import CloudAsset, UneditedAsset

    run = s.get(ScanRun, run_id)
    if not run or run.state != "COMPLETE":
        return [], [], []
    lib = s.get(Library, run.library_id)
    policy = effective_policy(s, lib.account_id)
    if policy == "original":
        return [], [], []
    if archive_only and (policy != "update" or not s.scalar(select(EditCommit.id).limit(1))):
        return [], [], []
    current = dict(
        s.execute(
            select(CloudResource.external_resource_key, CloudResource.id)
            .join(ScanAssetResource, ScanAssetResource.resource_id == CloudResource.id)
            .where(
                ScanAssetResource.scan_id == run.id,
                ScanAssetResource.required.is_(True),
                CloudResource.external_resource_key.endswith(":adjusted"),
            )
        ).all()
    )
    managed = s.execute(
        select(EditCommit, CloudResource.external_resource_key)
        .join(CloudResource, CloudResource.id == EditCommit.resource_id)
        .where(CloudResource.library_id == run.library_id, EditCommit.state == "CURRENT")
    ).all()
    prior = {key: j for j, key in sorted(managed, key=lambda item: item[0].id)}
    replace = [
        key
        for key, rid in current.items()
        if key in prior and prior[key].resource_id != rid and policy == "update"
    ]
    pending = [
        key for key, rid in current.items() if key not in prior or prior[key].resource_id != rid
    ]
    if not prior or policy != "update":
        return pending, replace, []
    restored = set(
        s.scalars(
            select(CloudAsset.external_asset_id)
            .join(UneditedAsset, UneditedAsset.asset_id == CloudAsset.id)
            .where(UneditedAsset.scan_id == run_id)
        )
    )
    # Every copy still named CURRENT for a restored slot, not only the newest one:
    # an edition saved under another extension has its own commit and path.
    archive = [
        j
        for j, key in managed
        if key not in current and key.rsplit(":", 2)[0].partition("@")[2] in restored
    ]
    return pending, replace, archive


def retire_restored(factory, run_id):
    with publication_lock, factory() as s:
        run = s.get(ScanRun, run_id)
        if run is None or run.state != "COMPLETE":
            return 0
        _, _, rows = edit_actions(s, run_id)
        ids = [r.id for r in rows]
    for jid in ids:
        with publication_lock, factory() as s:
            s.execute(text("BEGIN IMMEDIATE"))
            j = s.get(EditCommit, jid)
            if j.state != "CURRENT":
                continue
            lib_id = s.get(CloudResource, j.resource_id).library_id
            account = s.get(Library, lib_id).account_id
            if effective_policy(s, account) != "update":
                raise ValueError("edit policy changed")
            latest = s.scalar(
                select(ScanRun)
                .where(ScanRun.library_id == lib_id)
                .order_by(ScanRun.id.desc())
                .limit(1)
            )
            if latest.id != run_id:
                # A confirmation can follow the selected run. Require fresh, explicit
                # evidence of restoration even if its resource digest is unchanged.
                original = s.get(ScanRun, run_id)
                if (
                    not original.manifest_digest
                    or latest.manifest_digest != original.manifest_digest
                    or j not in edit_actions(s, latest.id, archive_only=True)[2]
                ):
                    raise ValueError("scan changed")
            root = Path(s.get(StorageRoot, j.root_id).root_path)
            src = _path(root, j.relative_path)
            lf = s.scalar(
                select(LocalFile).where(
                    LocalFile.storage_root_id == j.root_id,
                    LocalFile.relative_path == j.relative_path,
                )
            )
            if (
                not lf
                or lf.resource_id != j.resource_id
                or lf.sha256 != j.digest
                or _digest(src) != j.digest
            ):
                raise ValueError("local edit modified")
            archive = f".icloudpd-history/reverted-{j.id}{src.suffix}"
            dest = _path(root, archive)
            if dest.exists():
                kept = dest.samefile(src) or _digest(dest) == j.digest
                if not kept:
                    raise ValueError("archive conflict")
            else:
                _keep(root, src, j.digest, archive)
                kept = True
            j.state = "ARCHIVED"
            j.archive = archive
            lf.relative_path = archive
            lf.state = "ARCHIVED"
            s.commit()
            # Only a copy proven identical may take the place of the file being removed.
            if kept and src.exists():
                src.unlink()
                _sync_dir(src.parent)
    return len(ids)
