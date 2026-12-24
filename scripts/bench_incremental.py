"""Measure what a scan costs on synthetic libraries. Offline: nothing touches iCloud.

    .venv/bin/python scripts/bench_incremental.py --sizes 1000 10000 --out bench.json

For each library size the script builds a fake library (half of the assets carry a
Live Photo component) and records what each kind of scan does: requests to the
zone, enumerated pages, SQL statements, wall time, peak memory, database growth
and new download tasks. The smallest size also has verified local copies, so that
"no disk walk, no file hash" is a measured fact rather than an assumption.

Every size runs in its own process: peak memory is reported per process.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
import resource
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from sqlalchemy import event, func, select, text

# The editable install is not guaranteed; import the checkout being measured.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.adapters.fake.adapter import FakeAdapter, FakeAssetSpec, FakeResourceSpec
from backend.app.domain.dtos import AssetDTO
from backend.app.domain.enums import MediaType, ResourceRole
from backend.app.persistence.models import (
    CloudResource,
    LibraryCursor,
    LocalFile,
    ScanAsset,
    ScanAssetResource,
    ScanRun,
    Setting,
    StorageRoot,
    SyncTask,
)
from backend.app.service import ServiceContainer
from backend.app.service.scanning import BaselineRequired

COPIES_BELOW = 2000


class MemoryStore:
    """Stands in for the encrypted token store; keeps values in memory only."""

    def __init__(self):
        self.data = {}

    def get(self, name):
        return self.data.get(name)

    def set(self, name, value):
        self.data[name] = value

    def delete(self, name):
        self.data.pop(name, None)


class ZoneFake(FakeAdapter):
    """Fake library whose change stream is scripted by the benchmark."""

    def __init__(self, assets, page_size):
        super().__init__(assets, page_size=page_size)
        self._auth = "AUTHENTICATED"
        self.cursor_store = MemoryStore()
        self.set_scan_account = lambda account_id: None
        self.zone_calls = 0
        self.pages = 0
        self.rounds = 0
        self.token = "t0"
        self.pending: list[AssetDTO] = []
        self.removed: set[str] = set()
        self._config_sizes = lambda: {"original", "adjusted"}

    def zone_checkpoint(self, route):
        return {"zoneName": "PrimarySync"}, self.token

    def zone_changes(self, route, zone, token):
        self.zone_calls += 1
        assert token == self.token, "the zone was read from a token that was never committed"
        self.rounds += 1
        assets, removed, self.pending, self.removed = self.pending, self.removed, [], set()
        if assets or removed:
            self.token = f"t{self.rounds}"
        return assets, removed, self.token, 1

    def queue(self, assets=(), removed=()):
        self.pending.extend(assets)
        self.removed |= set(removed)

    def fetch_page(self, library_id, cursor, page_size):
        self.pages += 1
        return super().fetch_page(library_id, cursor, page_size)


def rss_mb():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1 << 20)


class Probe:
    """Counts the work a scan performs."""

    def __init__(self, container):
        self.c = container
        self.engine = container.session_factory.kw["bind"]
        self.db_path = Path(self.engine.url.database)
        self.sql = self.enqueues = self.walks = self.verifications = self.hashes = 0
        event.listen(self.engine, "before_cursor_execute", lambda *a: self._add("sql"))
        self._wrap(container.queue, "enqueue", "enqueues")
        self._wrap(container, "_index_local_files", "walks")
        self._wrap(container, "start_background_verification", "verifications")
        from backend.app.downloads import scrub

        self._wrap(scrub, "_sha256_of_file", "hashes")
        self._wrap(hashlib, "file_digest", "hashes")

    def _add(self, counter):
        setattr(self, counter, getattr(self, counter) + 1)

    def _wrap(self, obj, name, counter):
        real = getattr(obj, name)

        def wrapped(*args, **kwargs):
            self._add(counter)
            return real(*args, **kwargs)

        setattr(obj, name, wrapped)

    def rows(self):
        with self.c.session_factory() as s:
            return {
                table.__tablename__: s.scalar(select(func.count()).select_from(table))
                for table in (ScanRun, ScanAsset, ScanAssetResource, SyncTask)
            }

    def db_bytes(self):
        with self.c.session_factory() as s:
            s.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
            s.commit()
        return sum(p.stat().st_size for p in self.db_path.parent.glob(self.db_path.name + "*"))


def build(work, size, page_size):
    # Automatic deltas are opt-in per library; the benchmark opts in for its only one.
    os.environ["ICLOUDPD_AUTO_DELTA"] = "*"
    assets = []
    for n in range(size):
        resources = [FakeResourceSpec(f"m{n}:original_image:original", "v1", size=64)]
        if n % 2:  # a Live Photo: still image plus motion component
            resources.append(FakeResourceSpec(f"m{n}:live_motion:original", "v1", size=96))
        assets.append(FakeAssetSpec(f"a{n}", resources=resources))
    root = work / "photos"
    root.mkdir()
    adapter = ZoneFake(assets, page_size)
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{work / 'bench.db'}",
        adapter=adapter,
        storage_root_path=str(root),
    )
    container.bootstrap_account()
    with container.session_factory() as s, s.begin():
        s.add(Setting(key=f"edited_policy:{container.account_id}", value="update"))
    return container, adapter, Probe(container), root


def add_local_copies(container, root):
    """Files for every original, already backed up and verified."""
    with container.session_factory() as s:
        rid = s.scalar(select(StorageRoot.id).where(StorageRoot.root_path == str(root)))
        for r in s.scalars(select(CloudResource)):
            body = b"\x00" * r.expected_size
            (root / f"{r.id}.bin").write_bytes(body)
            s.add(
                LocalFile(
                    resource_id=r.id,
                    storage_root_id=rid,
                    relative_path=f"{r.id}.bin",
                    size_bytes=r.expected_size,
                    sha256=hashlib.sha256(body).hexdigest(),
                    state="ACTIVE",
                    verify_level="TRANSFER_VERIFIED",
                )
            )
        s.commit()


def edited(adapter, index, version):
    spec = adapter.assets[index]
    spec.resources.append(
        FakeResourceSpec(
            f"m{index}@a{index}:edited_image:adjusted",
            version,
            role=ResourceRole.EDITED_IMAGE,
            size=4,
        )
    )
    return AssetDTO(spec.asset_id, MediaType.IMAGE, tuple(r.to_dto() for r in spec.resources))


def measure(probe, adapter, fn):
    gc.collect()
    before = dict(rows=probe.rows(), db=probe.db_bytes(), zone=adapter.zone_calls, pages=adapter.pages)
    for counter in ("sql", "enqueues", "walks", "verifications", "hashes"):
        setattr(probe, counter, 0)
    start = time.perf_counter()
    try:
        fn()
        outcome = "ok"
    except BaselineRequired:
        outcome = "falls back to a full scan"
    seconds = time.perf_counter() - start
    after = dict(rows=probe.rows(), db=probe.db_bytes(), zone=adapter.zone_calls, pages=adapter.pages)
    return {
        "outcome": outcome,
        "seconds": round(seconds, 2),
        "zone_requests": after["zone"] - before["zone"],
        "pages": after["pages"] - before["pages"],
        "sql": probe.sql,
        "enqueues": probe.enqueues,
        "walks": probe.walks,
        "verifications": probe.verifications,
        "file_hashes": probe.hashes,
        "db_kb": round((after["db"] - before["db"]) / 1024),
        "peak_rss_mb": round(rss_mb()),
        "new_rows": {k: after["rows"][k] - before["rows"][k] for k in before["rows"]},
    }


def scan(container, mode="auto"):
    return lambda: container.start_scan(mode=mode)


def run(size, page_size):
    with tempfile.TemporaryDirectory(prefix=f"bench-{size}-") as folder:
        work = Path(folder)
        container, adapter, probe, root = build(work, size, page_size)
        cases = {}

        cases["full scan, first"] = measure(probe, adapter, scan(container))
        if size < COPIES_BELOW:
            add_local_copies(container, root)
            cases["scan with local copies present"] = measure(probe, adapter, scan(container))
        cases["empty delta"] = measure(probe, adapter, scan(container))

        first = adapter.assets[0]
        adapter.queue([adapter._asset_dto(first)])
        cases["favourite only"] = measure(probe, adapter, scan(container))

        adapter.queue([edited(adapter, 0, "e1")])
        cases["one asset edited"] = measure(probe, adapter, scan(container))
        planned = container.start_sync()
        cases["one asset edited"]["planned_downloads"] = sum(planned[1].values())
        adapter.queue([edited(adapter, 0, "e2")])
        cases["same asset edited again"] = measure(probe, adapter, scan(container))

        nxt = 1
        for count in (100, 1000, 2000, 2001):
            if nxt + count >= size:
                continue
            adapter.queue(edited(adapter, n, "e1") for n in range(nxt, nxt + count))
            cases[f"{count} assets edited"] = measure(probe, adapter, scan(container))
            nxt += count

        storm = {f"a{n}" for n in range(nxt, min(size, nxt + 1000))}
        adapter.queue(removed=storm)
        cases[f"{len(storm)} assets deleted"] = measure(probe, adapter, scan(container))

        def full_scan_with_a_late_edit():
            real = adapter.fetch_page
            landed = False

            def page(library_id, cursor, page_size):
                nonlocal landed
                result = real(library_id, cursor, page_size)
                if not landed:  # the edit reaches the zone while the enumeration is running
                    landed = True
                    adapter.queue([edited(adapter, size - 1, "late")])
                return result

            adapter.fetch_page = page
            try:
                return container.start_scan(confirmation=True)
            finally:
                adapter.fetch_page = real

        cases["full scan with one late edit"] = measure(probe, adapter, full_scan_with_a_late_edit)
        with container.session_factory() as s:
            cursor = s.scalar(select(LibraryCursor))
            runs = s.scalar(select(func.count()).select_from(ScanRun).where(ScanRun.state != "COMPLETE"))
            cursor_state = dict(mode=cursor.mode, changes=cursor.changes)
        return {
            "size": size,
            "local_copies": size < COPIES_BELOW,
            "peak_rss_mb": round(rss_mb()),
            "db_mb": round(probe.db_bytes() / (1 << 20), 1),
            "tokens_kept": len(adapter.cursor_store.data),
            "unfinished_runs": runs,
            "cursor": cursor_state,
            "cases": cases,
        }


COLUMNS = (
    ("zone_requests", "zone requests"),
    ("pages", "pages"),
    ("sql", "SQL"),
    ("enqueues", "tasks"),
    ("walks", "walks"),
    ("verifications", "hash passes"),
    ("file_hashes", "hashes"),
)
# Only meaningful when local copies exist.
DISK_COLUMNS = ("walks", "verifications", "file_hashes")


def growth(kb):
    return f"{kb:,} KB" if abs(kb) < 10240 else f"{kb / 1024:.1f} MB"


def table(groups):
    head = " | ".join(label for _, label in COLUMNS)
    lines = [
        f"| library | case | result | seconds | {head} | DB growth | new rows |",
        "|---|---|---|---:|" + "---:|" * len(COLUMNS) + "---:|---|",
    ]
    for group in groups:
        where = f"{group['size']:,}" + (" (with local copies)" if group["local_copies"] else "")
        for name, case in group["cases"].items():
            rows = ", ".join(f"{k} +{v}" for k, v in case["new_rows"].items() if v) or "none"
            values = " | ".join(
                "—" if key in DISK_COLUMNS and not group["local_copies"] else f"{case[key]:,}"
                for key, _ in COLUMNS
            )
            lines.append(
                f"| {where} | {name} | {case['outcome']} | {case['seconds']:.2f} | {values} | "
                f"{growth(case['db_kb'])} | {rows} |"
            )
    lines.append("")
    for group in groups:
        lines.append(
            f"{group['size']:,} assets: peak memory {group['peak_rss_mb']} MB, "
            f"database {group['db_mb']} MB, change tokens kept {group['tokens_kept']}, "
            f"unfinished runs {group['unfinished_runs']}."
        )
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Benchmark scans on synthetic libraries.")
    parser.add_argument("--sizes", nargs="+", type=int, default=[1000, 10000])
    parser.add_argument("--page-size", type=int, default=200)
    parser.add_argument("--single", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.single:
        print(json.dumps(run(args.single, args.page_size)))
        return
    groups = []
    for size in args.sizes:
        result = subprocess.run(
            [sys.executable, __file__, "--single", str(size), "--page-size", str(args.page_size)],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            sys.exit(f"size {size} failed:\n{result.stderr[-2000:]}")
        groups.append(json.loads(result.stdout.strip().splitlines()[-1]))
    print(table(groups))
    if args.out:
        args.out.write_text(json.dumps(groups, indent=2))


if __name__ == "__main__":
    main()
