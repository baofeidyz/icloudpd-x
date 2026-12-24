"""Publish a zone delta against an immutable manifest, never against a partial run."""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import insert, literal, select

from backend.app.persistence.models import (
    CloudAsset,
    CloudResource,
    LibraryCursor,
    ScanAsset,
    ScanAssetResource,
    ScanRun,
    UneditedAsset,
)
from backend.app.persistence.repos import upsert_cloud_asset, upsert_cloud_resource

from .scanner import _count_unique_assets, _manifest_digest

logger = logging.getLogger(__name__)

# Change tokens live in the account's secret store under this prefix, one per cursor row.
TOKEN_REF_PREFIX = "delta-"


def prune_cursor_secrets(factory, store):
    """Forget stored change tokens that no checkpoint row references any more.

    A crash between the database commit and the cleanup, or a library removed
    from the database, would otherwise keep an account's token on disk for good.
    Only run where no publication is in flight (the caller holds the scan lock).
    """
    names = getattr(store, "names", None)
    if names is None:
        return 0
    with factory() as s:
        live = set(s.scalars(select(LibraryCursor.token_ref)))
    removed = 0
    for name in names():
        if name.startswith(TOKEN_REF_PREFIX) and name not in live:
            store.delete(name)
            removed += 1
    return removed


def scope_hash(account, route, zone, sizes, policy):
    return hashlib.sha256(
        json.dumps([account, route, zone, sorted(sizes or []), policy], sort_keys=True).encode()
    ).hexdigest()


def required(resource, policy, edits):
    return policy.is_required(resource.role) or (
        edits and resource.external_resource_key.endswith(":adjusted")
    )


def _metadata_only(s, previous_id, library_id, assets, policy, edits):
    """True when the changed records carry no backup-relevant difference.

    Members, resource versions, roles, required flags and the explicit
    "unedited" evidence must all match the previous projection. Anything else,
    including an asset the previous run never saw, is a real change.
    """
    for asset in assets:
        row = s.execute(
            select(CloudAsset.id, CloudAsset.expected_roles_json).where(
                CloudAsset.library_id == library_id,
                CloudAsset.external_asset_id == asset.external_asset_id,
            )
        ).first()
        if row is None:
            return False
        cloud_id, roles_json = row
        expected = (
            json.dumps(sorted(asset.expected_resource_roles))
            if asset.expected_resource_roles
            else None
        )
        if expected is not None and expected != roles_json:
            return False
        if s.get(ScanAsset, {"scan_id": previous_id, "asset_id": cloud_id}) is None:
            return False
        if (s.get(UneditedAsset, {"scan_id": previous_id, "asset_id": cloud_id}) is not None) != bool(
            asset.confirmed_unedited
        ):
            return False
        prior = {
            (key, version, role): flag
            for key, version, role, flag in s.execute(
                select(
                    CloudResource.external_resource_key,
                    CloudResource.version_key,
                    CloudResource.role,
                    ScanAssetResource.required,
                )
                .join(ScanAssetResource, ScanAssetResource.resource_id == CloudResource.id)
                .where(
                    ScanAssetResource.scan_id == previous_id,
                    ScanAssetResource.asset_id == cloud_id,
                )
            ).all()
        }
        wanted = {
            (r.external_resource_key, r.version_key, r.role.value): required(r, policy, edits)
            for r in asset.resources
        }
        if prior != wanted:
            return False
    return True


def publish(s, previous, assets, removed, pages, policy, edits):
    """Materialise the current projection with SQL, without reading local files."""
    touched = set(removed) | {a.external_asset_id for a in assets}
    if not touched:
        return previous.id
    if not removed and _metadata_only(s, previous.id, previous.library_id, assets, policy, edits):
        # A favourite or a replayed record: advance the token, keep the confirmed run.
        return previous.id
    run = ScanRun(
        library_id=previous.library_id,
        previous_run_id=previous.id,
        state="COMPLETE",
        coverage_state="INCREMENTAL",
        terminal_observed=True,
        page_count=pages,
        duplicate_count=0,
        policy_version=previous.policy_version,
    )
    s.add(run)
    s.flush()
    excluded = select(CloudAsset.id).where(
        CloudAsset.library_id == run.library_id, CloudAsset.external_asset_id.in_(touched)
    )
    for table, columns in [
        (ScanAsset, ["asset_id"]),
        (UneditedAsset, ["asset_id"]),
        (ScanAssetResource, ["asset_id", "resource_id", "required"]),
    ]:
        values = select(literal(run.id), *(getattr(table, k) for k in columns)).where(
            table.scan_id == previous.id, table.asset_id.not_in(excluded)
        )
        s.execute(insert(table).from_select(["scan_id", *columns], values))
    for asset in assets:
        current = upsert_cloud_asset(s, run.library_id, asset)
        s.add(ScanAsset(scan_id=run.id, asset_id=current.id))
        if asset.confirmed_unedited:
            s.add(UneditedAsset(scan_id=run.id, asset_id=current.id))
        for resource in asset.resources:
            r = upsert_cloud_resource(s, run.library_id, resource)
            s.add(
                ScanAssetResource(
                    scan_id=run.id,
                    asset_id=current.id,
                    resource_id=r.id,
                    required=required(resource, policy, edits),
                )
            )
    s.flush()
    run.observed_unique_count = _count_unique_assets(s, run.id)
    run.manifest_digest = _manifest_digest(s, run.id)
    run.finished_at = datetime.now(UTC)
    return run.id


class Checkpoint:
    def __init__(self, container, adapter, library, target, edits):
        self.factory = container.session_factory
        self.policy = container.scanner.policy
        self.library_id = library.id
        self.adapter = adapter
        self.edits = edits
        self.route = target.routes[0]
        self.zone, self.initial = adapter.zone_checkpoint(self.route)
        self.scope = scope_hash(
            library.account_id,
            self.route,
            self.zone,
            adapter._config_sizes(),
            [edits, self.policy.version],
        )
        self.store = adapter.cursor_store

    def baseline(self, run_id):
        # Capture changes that landed between reading T0 and finishing enumeration.
        assets, removed, token, pages = self.adapter.zone_changes(
            self.route, self.zone, self.initial
        )
        return self.commit(run_id, token, delta=(assets, removed, pages), baseline=True)

    def apply(self, previous_id):
        with self.factory() as s:
            cursor = s.get(LibraryCursor, self.library_id)
            if (
                not cursor
                or cursor.run_id != previous_id
                or cursor.scope_hash != self.scope
                or (datetime.now(UTC) - cursor.full_at >= timedelta(days=7))
            ):
                return None
            old = self.store.get(cursor.token_ref)
        if not old:
            return None
        assets, removed, token, pages = self.adapter.zone_changes(self.route, self.zone, old)
        if not assets and not removed and old == token:
            with self.factory() as s, s.begin():
                current = s.get(LibraryCursor, self.library_id)
                if current.token_ref != cursor.token_ref or current.run_id != previous_id:
                    raise ValueError("stale cursor")
                current.mode = "incremental"
                current.changes = 0
                current.checked_at = datetime.now(UTC)
            return previous_id
        return self.commit(
            previous_id, token, delta=(assets, removed, pages), expected=cursor.token_ref
        )

    def commit(self, run_id, token, delta=None, expected=None, baseline=False):
        ref = TOKEN_REF_PREFIX + uuid.uuid4().hex
        self.store.set(ref, token)
        try:
            return self._publish(run_id, ref, delta, expected, baseline)
        except Exception:
            self.store.delete(ref)
            raise

    def _publish(self, run_id, ref, delta, expected, baseline):
        with self.factory() as s, s.begin():
            run = s.get(ScanRun, run_id)
            if run.library_id != self.library_id or run.state != "COMPLETE":
                raise ValueError("invalid baseline")
            cursor = s.get(LibraryCursor, self.library_id)
            old = cursor.token_ref if cursor else None
            now = datetime.now(UTC)
            rebaseline = baseline or delta is None
            if not rebaseline and (not cursor or old != expected or cursor.run_id != run_id):
                raise ValueError("stale cursor")
            assets, removed, pages = delta or ([], set(), 0)
            run_id = publish(s, run, assets, removed, pages, self.policy, self.edits != "original")
            # Attach the cursor only once every column is known: publishing runs
            # queries, and an autoflush of a half-built row would fail the commit.
            if cursor is None:
                cursor = LibraryCursor(library_id=self.library_id)
                s.add(cursor)
            if rebaseline:
                cursor.full_at = now
            cursor.changes = len(assets) + len(removed)
            cursor.mode = "full" if run_id == run.id and rebaseline else "incremental"
            cursor.run_id = run_id
            cursor.token_ref = ref
            cursor.scope_hash = self.scope
            cursor.checked_at = now
        if old:
            try:
                self.store.delete(old)
            except Exception:
                logger.warning("old checkpoint cleanup deferred")
        return run_id
