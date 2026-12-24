"""Shadow comparison: does the delta projection equal a fresh full enumeration?

Read-only by construction. The tool scans (it never starts a backup) and reports
counts; the verdict is advice for a person and never switches automatic deltas on.
Run it against an isolated configuration, one library at a time.

Each round enumerates an independent reference first and then advances the
projection to the current change token, so the projection is never behind the
reference. If that catch-up applied changes, the reference may simply be older
than the projection and the round proves nothing: it repeats until the library
stands still.
"""

from __future__ import annotations

import hashlib
import json
import time

from sqlalchemy import select

from backend.app.domain.dtos import AssetDTO
from backend.app.persistence.models import (
    CloudAsset,
    CloudResource,
    ScanAsset,
    ScanAssetResource,
    ScanRun,
)

PAGE_SIZE = 200
SAMPLES = 8
CATEGORIES = (
    "missing_asset",
    "extra_asset",
    "missing_resource",
    "extra_resource",
    "version_mismatch",
    "master_mismatch",
    "expected_components_mismatch",
)
DIFFERENCES = "differences: keep automatic deltas off for this library"
KEPT_CHANGING = "inconclusive: the library kept changing"
NOTHING_RAN = "inconclusive: no round completed"
NOT_TESTED = "not tested: every scan was a full rebuild"
NO_CHANGE = "consistent, but no change was observed while comparing"
CONSISTENT = "consistent"


def _opaque(value):
    """A stable tag for one record that does not reveal the record."""
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def view_of(asset: AssetDTO) -> dict:
    return {
        "resources": frozenset(
            (r.external_resource_key, r.version_key, r.role.value) for r in asset.resources
        ),
        "expected": tuple(sorted(asset.expected_resource_roles)),
    }


def _masters(view):
    return tuple(sorted({key.split("@", 1)[0].split(":", 1)[0] for key, _, _ in view["resources"]}))


def reference_set(adapter, route):
    """One independent full enumeration, page by page, as a full scan would read it."""
    views, cursor, pages = {}, None, 0
    while True:
        page = adapter.fetch_page(route, cursor, PAGE_SIZE)
        pages += 1
        for asset in page.assets:
            views[asset.external_asset_id] = view_of(asset)
        if page.terminal or page.next_cursor is None:
            return views, {"pages": pages, "cloud_count": page.expected_total}
        cursor = page.next_cursor


def projection(container, run_id):
    """What one scan recorded, read straight from its manifest."""
    with container.session_factory() as s:
        out: dict[str, dict] = {}
        for external_id, roles, key, version, role in s.execute(
            select(
                CloudAsset.external_asset_id,
                CloudAsset.expected_roles_json,
                CloudResource.external_resource_key,
                CloudResource.version_key,
                CloudResource.role,
            )
            .select_from(ScanAsset)
            .join(CloudAsset, CloudAsset.id == ScanAsset.asset_id)
            .outerjoin(
                ScanAssetResource,
                (ScanAssetResource.scan_id == ScanAsset.scan_id)
                & (ScanAssetResource.asset_id == ScanAsset.asset_id),
            )
            .outerjoin(CloudResource, CloudResource.id == ScanAssetResource.resource_id)
            .where(ScanAsset.scan_id == run_id)
        ):
            view = out.setdefault(
                external_id,
                {"resources": set(), "expected": tuple(sorted(json.loads(roles))) if roles else ()},
            )
            if key is not None:
                view["resources"].add((key, version, role))
        for view in out.values():
            view["resources"] = frozenset(view["resources"])
        return out


def compare(reference, projection):
    """Classify every difference between a full enumeration and the projection."""
    report = {
        "assets_reference": len(reference),
        "assets_projection": len(projection),
        "differences": {name: 0 for name in CATEGORIES},
        # Opaque tags only: enough to line a record up with a device, no identifiers.
        "samples": {name: [] for name in CATEGORIES},
    }

    def note(category, asset_id):
        report["differences"][category] += 1
        if len(report["samples"][category]) < SAMPLES:
            report["samples"][category].append(_opaque(asset_id))

    for asset_id, view in reference.items():
        found = projection.get(asset_id)
        if found is None:
            note("missing_asset", asset_id)
            continue
        if _masters(view) != _masters(found):
            # Every resource differs then; naming the master once is enough.
            note("master_mismatch", asset_id)
            continue
        # An expectation missing on either side proves nothing about the other.
        if view["expected"] and found["expected"] and view["expected"] != found["expected"]:
            note("expected_components_mismatch", asset_id)
        for key, _version, role in view["resources"] - found["resources"]:
            if any(k == key and r == role for k, _v, r in found["resources"]):
                note("version_mismatch", asset_id)
            else:
                note("missing_resource", asset_id)
        for key, _version, role in found["resources"] - view["resources"]:
            if not any(k == key and r == role for k, _v, r in view["resources"]):
                note("extra_resource", asset_id)
    for asset_id in projection.keys() - reference.keys():
        note("extra_asset", asset_id)
    report["total"] = sum(report["differences"].values())
    return report


def compare_library(
    container, adapter, account_id, target, *, rounds=1, interval=0.0, between_rounds=None
):
    """Compare one library, repeating until a round can be trusted.

    ``between_rounds(index)`` runs before each round after the first; tests use it
    to script what the library does in the meantime.
    """
    route = target.routes[0]
    key = f"{account_id}:{target.external_library_id}"
    report = {"route_kind": route.split(":", 1)[0], "rounds": []}
    previous = None
    for index in range(rounds):
        if index:
            if interval:
                time.sleep(interval)
            if between_rounds:
                between_rounds(index)
        started = time.perf_counter()
        enumerated = 0
        real = adapter.fetch_page

        def counted(route, cursor, page_size, fetch=real):
            nonlocal enumerated
            enumerated += 1
            return fetch(route, cursor, page_size)

        adapter.fetch_page = counted
        try:
            # The baseline is itself a full enumeration; a reference beside it says nothing.
            enumeration = None
            if previous is not None:
                reference, enumeration = reference_set(adapter, route)
            enumerated = 0
            run_id = container.start_scan(account_id=account_id, mode="auto")[key]
            with container.session_factory() as s:
                run = s.get(ScanRun, run_id)
                state = (run.state, run.coverage_state) if run else (None, None)
            found = None
            if state in (("COMPLETE", "INCREMENTAL"), ("COMPLETE", "COMPLETE_OBSERVED")):
                found = projection(container, run_id)
        except Exception as exc:  # noqa: BLE001 —— a failed round proves nothing either way
            report["rounds"].append({"error": exc.__class__.__name__})
            continue
        finally:
            adapter.fetch_page = real
        if found is None:
            # Say what the scan recorded, by code only: a person needs the cause, not the data.
            with container.session_factory() as s:
                run = s.get(ScanRun, run_id)
                try:
                    detail = json.loads(run.error_detail or "[]")
                except ValueError:
                    detail = []
                codes = {}
                for problem in detail if isinstance(detail, list) else []:
                    code = problem.get("code", "UNKNOWN") if isinstance(problem, dict) else "UNKNOWN"
                    codes[code] = codes.get(code, 0) + 1
                report["rounds"].append(
                    {
                        "error": "scan did not complete",
                        "scan_state": run.state,
                        "coverage": run.coverage_state,
                        "error_code": run.error_code,
                        "problem_codes": codes,
                        "assets_recorded": run.observed_unique_count,
                        "pages": run.page_count,
                        "seconds": round(time.perf_counter() - started, 1),
                    }
                )
            continue
        # An empty delta leaves the previous run in place, so the run's own kind
        # says nothing. Whether a page was enumerated during the scan does.
        via_delta = enumerated == 0
        moved = previous is not None and run_id != previous
        if enumeration is None:
            row = {"assets_projection": len(found), "total": 0, "differences": {}, "samples": {}}
        else:
            row = compare(reference, found)
        row.update(
            seconds=round(time.perf_counter() - started, 1),
            enumeration=enumeration,
            pages_during_scan=enumerated,
            via_delta=via_delta,
            rebuilt=not via_delta and previous is not None,
            moved=moved,
            fallback=next(
                (
                    row.get("fallback")
                    for row in container.checkpoint_status()
                    if row["library"] == target.external_library_id
                    and row["account_id"] == account_id
                ),
                "no checkpoint was established",
            ),
        )
        # The projection caught up after the reference was read: only "no
        # difference" is trustworthy from such a round, never a difference.
        row["conclusive"] = not moved or row["total"] == 0
        previous = run_id
        report["rounds"].append(row)

    done = [r for r in report["rounds"] if "error" not in r]
    conclusive = [r for r in done if r["conclusive"]]
    deltas = [r for r in conclusive if r["via_delta"]]
    report["failed_rounds"] = len(report["rounds"]) - len(done)
    report["full_rebuilds"] = sum(1 for r in done if r["rebuilt"])
    report["delta_rounds"] = len(deltas)
    report["delta_rounds_with_changes"] = sum(1 for r in deltas if r["moved"])
    if any(r["total"] for r in conclusive):
        report["verdict"] = DIFFERENCES
    elif not done:
        report["verdict"] = NOTHING_RAN
    elif not deltas and any(r["via_delta"] for r in done):
        # Deltas ran, but none in a window quiet enough to judge.
        report["verdict"] = KEPT_CHANGING
    elif not deltas:
        report["verdict"] = NOT_TESTED
    elif not report["delta_rounds_with_changes"]:
        report["verdict"] = NO_CHANGE
    else:
        report["verdict"] = CONSISTENT
    return report
