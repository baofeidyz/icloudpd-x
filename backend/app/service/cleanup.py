"""Read the existing scan manifest and guard single-asset cloud writes."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections import defaultdict
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import func, select, tuple_
from sqlalchemy.exc import IntegrityError

from backend.app.adapters.base import AdapterError
from backend.app.domain.backup_scope import PRIMARY_LIBRARY_ID
from backend.app.domain.enums import ResourceRole
from backend.app.lifecycle import stopping
from backend.app.persistence.models import (
    Account,
    CleanupClaim,
    CloudAsset,
    CloudResource,
    Library,
    LocalFile,
    ScanAsset,
    ScanRun,
    StorageRoot,
    SyncTask,
)
from backend.app.persistence.models import (
    ScanAssetResource as Member,
)


class CleanupError(Exception):
    def __init__(self, code: str):
        super().__init__(
            {
                "STALE_SNAPSHOT": "Refresh the inventory and select the file again.",
                "BACKUP_REQUIRED": "Backup not verified. Use Photos on iOS, iPadOS or macOS to delete manually.",
                "CLEANUP_UNAVAILABLE": "Could not verify the current cloud asset.",
                "CLEANUP_UNCERTAIN": "Check Recently Deleted on your Apple device and rescan.",
            }[code]
        )
        self.code = code


@dataclass(frozen=True)
class VerifiedCopy:
    root: str
    relative: str
    size: int
    sha256: str

    def fingerprint(self, *, verify: bool) -> tuple[int, ...]:
        """Check the exact regular file under its root. Reject replaced files during hashing."""
        try:
            root = Path(self.root).resolve(strict=True)
            relative = Path(self.relative)
            path = root / relative
            if (
                relative.is_absolute()
                or ".." in relative.parts
                or path.resolve(strict=True) != path
            ):
                raise ValueError
            with open(path, "rb", opener=_open_regular) as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size != self.size:
                    raise ValueError
                if verify and hashlib.file_digest(stream, "sha256").hexdigest() != self.sha256:
                    raise ValueError
                return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
        except (OSError, ValueError, RuntimeError) as exc:
            raise CleanupError("BACKUP_REQUIRED") from exc


def _open_regular(path, flags):
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def _snapshots(container, session, account_id):
    """Use one complete run per selected library. Never fall back to another account."""
    scopes = {s.external_library_id: s.scope for s in container.selected_scopes(account_id)}
    latest = (
        select(func.max(ScanRun.id), Library.external_library_id, Library.scope)
        .join(Library, Library.id == ScanRun.library_id)
        .where(
            Library.account_id == account_id,
            Library.external_library_id.in_(scopes),
            ScanRun.state == "COMPLETE",
        )
        .group_by(Library.id)
    )
    return {
        run: (external, scope)
        for run, external, scope in session.execute(latest)
        if scopes[external] == scope and session.get(ScanRun, run).coverage_state == "COMPLETE_OBSERVED"
    }


def _members(scans):
    claimed = (
        select(CleanupClaim)
        .where(CleanupClaim.scan_id == Member.scan_id, CleanupClaim.asset_id == Member.asset_id)
        .exists()
    )
    return (
        select(Member.scan_id, Member.asset_id, Member.resource_id)
        .join(ScanRun, ScanRun.id == Member.scan_id)
        .join(CloudAsset, CloudAsset.id == Member.asset_id)
        .join(CloudResource, CloudResource.id == Member.resource_id)
        .join(
            ScanAsset,
            (ScanAsset.scan_id == Member.scan_id) & (ScanAsset.asset_id == Member.asset_id),
        )
        .where(
            Member.scan_id.in_(scans),
            ~claimed,
            CloudAsset.library_id == ScanRun.library_id,
            CloudResource.library_id == ScanRun.library_id,
        )
    )


def _copies(session, resources):
    """Batch-load evidence for all components on the page, including filtered-out siblings."""
    blocked = set(
        session.scalars(
            select(SyncTask.resource_id).where(
                SyncTask.resource_id.in_(resources),
                SyncTask.state.not_in(("VERIFIED", "CANCELLED")),
            )
        )
    )
    # TRANSFER_VERIFIED is the most verification can prove, so it is what a
    # verified copy means here. The other name may exist in older databases.
    levels = {"TRANSFER_VERIFIED", "REMOTE_HASH_VERIFIED"}
    rows = session.execute(
        select(LocalFile, StorageRoot.root_path)
        .join(StorageRoot)
        .where(LocalFile.resource_id.in_(resources), LocalFile.state == "ACTIVE")
        .order_by(LocalFile.verified_at.desc(), LocalFile.id.desc())
    )
    evidence = {}
    for local, root in rows:
        rid = local.resource_id
        if local.verify_level == "CORRUPT":
            blocked.add(rid)
        if (
            local.verify_level in levels
            and local.verified_at
            and local.size_bytes
            and local.size_bytes > 0
            and local.size_bytes == resources[rid].expected_size
            and re.fullmatch(r"[0-9a-f]{64}", local.sha256 or "")
        ):
            evidence.setdefault(
                rid, VerifiedCopy(root, local.relative_path, local.size_bytes, local.sha256)
            )
    return {rid: copy for rid, copy in evidence.items() if rid not in blocked}


def _components(session, rows):
    grouped = defaultdict(list)
    assets = {}
    resources = {}
    components = (
        select(Member.scan_id, CloudAsset, CloudResource)
        .join_from(Member, CloudAsset, CloudAsset.id == Member.asset_id)
        .join(CloudResource, CloudResource.id == Member.resource_id)
        .where(
            tuple_(Member.scan_id, Member.asset_id).in_({(r.scan_id, r.asset_id) for r in rows}),
        )
        .order_by(Member.resource_id)
    )
    for run, asset, res in session.execute(components):
        assets[asset.id] = asset
        grouped[run, asset.id].append(res)
        resources[res.id] = res
    return assets, grouped, _copies(session, resources)


def _evidence(asset, parts, copies):
    try:
        roles = json.loads(asset.expected_roles_json or "[]")
    except ValueError:
        return None
    available = {r.role for r in parts}
    if (
        not isinstance(roles, list)
        or not roles
        or not all(isinstance(role, str) and role in available for role in roles)
        or not available.intersection({"original_image", "original_video"})
        or not available.issubset(set(ResourceRole) - {ResourceRole.UNKNOWN})
        or any(r.library_id != asset.library_id or r.id not in copies for r in parts)
    ):
        return None
    result = {r.external_resource_key: copies[r.id] for r in parts}
    return result if len(result) == len(parts) and "" not in result else None


def _file(resource):
    return {
        "filename": resource.original_filename or "—",
        "size_bytes": resource.expected_size,
        "role": resource.role,
    }


def inventory(container, account_id, page, page_size, order, q, min_bytes):
    runtime = container.runtime_for(account_id)
    supported = callable(getattr(runtime.adapter, "move_to_recently_deleted", None))
    with container.session_factory() as session:
        scans = _snapshots(container, session, account_id)
        query = _members(scans)
        if q:
            query = query.where(CloudResource.original_filename.icontains(q, autoescape=True))
        if min_bytes:
            query = query.where(CloudResource.expected_size >= min_bytes)
        total = session.scalar(select(func.count()).select_from(query.subquery()))
        size = CloudResource.expected_size
        rows = session.execute(
            query.order_by(
                (size.asc() if order == "asc" else size.desc()).nulls_last(),
                Member.asset_id,
                Member.resource_id,
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        assets, groups, copies = _components(session, rows)
        items = []
        for run, aid, rid in rows:
            parts = groups[run, aid]
            resource = next(r for r in parts if r.id == rid)
            try:
                captured = json.loads(resource.metadata_json or "{}").get("asset_date")
            except (ValueError, AttributeError):
                captured = None
            backed = bool(_evidence(assets[aid], parts, copies))
            items.append(
                {
                    **_file(resource),
                    "captured_at": captured if isinstance(captured, str) else None,
                    "scan_id": run,
                    "asset_id": aid,
                    "resource_id": rid,
                    "scope": scans[run][1],
                    "backed_up": backed,
                    "local_preview": rid in copies,
                    "can_delete": backed and supported,
                    "components": [
                        _file(r) for r in parts if r.library_id == assets[aid].library_id
                    ],
                }
            )
        return {"total": total, "items": items}


def _lookup(container, session, account_id, scan_id, asset_id, resource_id):
    runtime = container.runtime_for(account_id)
    account = session.get(Account, account_id)
    if not runtime or not account or account.opaque_account_key != runtime.account_key:
        raise CleanupError("STALE_SNAPSHOT")
    scans = _snapshots(container, session, account_id)
    row = session.execute(
        _members(scans).where(
            Member.scan_id == scan_id,
            Member.asset_id == asset_id,
            Member.resource_id == resource_id,
        )
    ).one_or_none()
    if row is None:
        raise CleanupError("STALE_SNAPSHOT")
    return runtime, scans, row


def preview_source(container, account_id, scan_id, asset_id, resource_id):
    with container.session_factory() as session:
        runtime, scans, _ = _lookup(container, session, account_id, scan_id, asset_id, resource_id)
        resource = session.get(CloudResource, resource_id)
        copy = _copies(session, {resource_id: resource}).get(resource_id)
        session.expunge(resource)
        return runtime.adapter, resource, copy, scans[scan_id][0], session.get(CloudAsset, asset_id).external_asset_id


def _target(container, account_id, scan_id, asset_id, resource_id, *, claim_for=None):
    with container.session_factory() as session, session.begin():
        runtime, scans, row = _lookup(container, session, account_id, scan_id, asset_id, resource_id)
        assets, groups, copies = _components(session, [row])
        asset = assets[asset_id]
        evidence = _evidence(asset, groups[scan_id, asset_id], copies)
        if not evidence:
            raise CleanupError("BACKUP_REQUIRED")
        library, _ = scans[scan_id]
        route = "library" if library == PRIMARY_LIBRARY_ID else library
        result = (runtime.account_key, runtime.adapter, route, asset.external_asset_id, evidence)
        if claim_for is not None:
            if result != claim_for:
                raise CleanupError("STALE_SNAPSHOT")
            session.add(CleanupClaim(scan_id=scan_id, asset_id=asset_id))
        return result


def remove_asset(container, account_id, scan_id, asset_id, resource_id):
    if stopping.is_set():
        raise CleanupError("CLEANUP_UNAVAILABLE")
    args = container, account_id, scan_id, asset_id, resource_id
    target = _target(*args)
    key, adapter, route, external_id, evidence = target
    move = getattr(adapter, "move_to_recently_deleted", None)
    if not callable(move):
        raise CleanupError("CLEANUP_UNAVAILABLE")
    fingerprints = {name: copy.fingerprint(verify=True) for name, copy in evidence.items()}

    # Do not hold database transactions or the scan lock during long network reads.
    with ExitStack() as stack:
        claimed = False

        def before_write():
            nonlocal claimed
            if stopping.is_set():
                raise CleanupError("CLEANUP_UNAVAILABLE")
            if not container._scan_lock.acquire(blocking=False):
                raise CleanupError("STALE_SNAPSHOT")
            stack.callback(container._scan_lock.release)
            for name, copy in evidence.items():
                if copy.fingerprint(verify=False) != fingerprints[name]:
                    raise CleanupError("BACKUP_REQUIRED")
            try:
                _target(*args, claim_for=target)
            except IntegrityError as exc:
                raise CleanupError("STALE_SNAPSHOT") from exc
            claimed = True

        try:
            move(
                route,
                external_id,
                {k: (v.size, v.sha256) for k, v in evidence.items()},
                account_key=key,
                before_write=before_write,
            )
        except AdapterError as exc:
            uncertain = claimed or exc.code == "CLEANUP_UNCERTAIN"
            raise CleanupError("CLEANUP_UNCERTAIN" if uncertain else "CLEANUP_UNAVAILABLE") from exc
        if not claimed:
            raise CleanupError("CLEANUP_UNCERTAIN")
