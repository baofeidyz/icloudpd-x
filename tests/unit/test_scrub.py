"""Scrub 测试：T10 场景（截断/损坏/移除）→ 校验失败 → 修复任务，原件保留。"""

from __future__ import annotations

import hashlib

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from backend.app.domain.enums import LocalFileState, VerifyLevel
from backend.app.downloads.scrub import ScrubService
from backend.app.jobs.queue import TaskQueue
from backend.app.persistence.db import _set_sqlite_pragmas
from backend.app.persistence.models import (
    Account,
    Base,
    CloudResource,
    Library,
    LocalFile,
    StorageRoot,
)

CONTENT = b"A" * 2048


@pytest.fixture()
def env(tmp_path):
    eng = create_engine(f"sqlite+pysqlite:///{tmp_path/'s.db'}")
    event.listen(eng, "connect", _set_sqlite_pragmas)
    Base.metadata.create_all(eng)
    storage = tmp_path / "photos"
    storage.mkdir()
    with Session(eng) as s, s.begin():
        s.add(Account(id=1, opaque_account_key="t"))
        s.add(Library(id=1, account_id=1, external_library_id="l"))
        s.add(StorageRoot(id=1, label="photos", root_path=str(storage)))
        s.flush()
        s.add(
            CloudResource(
                id=401, library_id=1, external_resource_key="res-scrub", version_key="v1",
                role="original_image", original_filename="img.jpg", expected_size=len(CONTENT),
            )
        )
    sf = sessionmaker(bind=eng, expire_on_commit=False)

    def add_local(rel, content, with_mtime=True):
        p = storage / rel
        p.write_bytes(content)
        stat = p.stat()
        with Session(eng) as s, s.begin():
            s.add(
                LocalFile(
                    resource_id=401, storage_root_id=1, relative_path=rel,
                    size_bytes=len(content), sha256=hashlib.sha256(content).hexdigest(),
                    verify_level=VerifyLevel.TRANSFER_VERIFIED.value, state="ACTIVE",
                    mtime_ns=stat.st_mtime_ns if with_mtime else None,
                )
            )

    return {"engine": eng, "session_factory": sf, "storage": storage, "add_local": add_local}


def test_intact_file_passes_fast(env):
    env["add_local"]("ok.jpg", CONTENT)
    report = ScrubService(env["session_factory"], TaskQueue(env["session_factory"])).run()
    assert report.checked == 1
    assert report.corrupt == []
    assert report.fast_screen_hit == 1  # mtime/size 未变 → 快速筛查命中，未重算哈希


def test_corrupt_file_detected_and_repair_task_created(env):
    """T10：内容损坏 → CORRUPT + 修复任务；异常原件保留（隔离）。"""
    env["add_local"]("bad.jpg", CONTENT, with_mtime=False)
    # 篡改内容（同大小不同字节，T09 精神）
    (env["storage"] / "bad.jpg").write_bytes(b"B" * len(CONTENT))
    report = ScrubService(env["session_factory"], TaskQueue(env["session_factory"])).run()
    assert report.corrupt == [1]
    assert report.repair_task_ids  # 修复任务已生成

    with Session(env["engine"]) as s:
        lf = s.get(LocalFile, 1)
        assert lf.state == LocalFileState.QUARANTINED.value
        assert lf.verify_level == VerifyLevel.CORRUPT.value
    # 原件仍在（隔离命名），未删除
    quarantined = list(env["storage"].glob(".corrupt-*"))
    assert len(quarantined) == 1


def test_truncated_file_detected(env):
    """T10：文件截断（大小变化）→ 重算哈希不符 → CORRUPT。"""
    env["add_local"]("trunc.jpg", CONTENT, with_mtime=False)
    (env["storage"] / "trunc.jpg").write_bytes(CONTENT[:100])
    report = ScrubService(env["session_factory"], TaskQueue(env["session_factory"])).run()
    assert report.corrupt == [1]


def test_removed_file_marked_missing(env):
    """T10：文件被移除 → MISSING（不删除 DB 记录，等待差异计算）。"""
    env["add_local"]("gone.jpg", CONTENT, with_mtime=False)
    (env["storage"] / "gone.jpg").unlink()
    report = ScrubService(env["session_factory"], TaskQueue(env["session_factory"])).run()
    assert report.missing_on_disk == [1]
    with Session(env["engine"]) as s:
        assert s.get(LocalFile, 1).state == LocalFileState.MISSING.value


def test_mtime_change_with_same_content_ok(env):
    """mtime 变化触发重算，但内容未变 → 不误报。"""
    env["add_local"]("touched.jpg", CONTENT, with_mtime=False)
    import os

    os.utime(env["storage"] / "touched.jpg", ns=(1_000_000_000, 1_000_000_000))
    report = ScrubService(env["session_factory"], TaskQueue(env["session_factory"])).run()
    assert report.corrupt == []
    with Session(env["engine"]) as s:
        lf = s.get(LocalFile, 1)
        assert lf.state == LocalFileState.ACTIVE.value
        assert lf.verified_at is not None


def test_rotation_covers_all_files_within_ceiling_runs(env):
    """审计 #8：LIMIT 固定队头会让尾部文件永不被校验（快筛命中不更新
    verified_at，队头名额被永久占用）。keyset 轮转保证 ceil(N/limit)+1 轮内
    全部 ACTIVE 文件都被检查（以全量哈希 ok 的 verified_at 落值为准）。"""
    from sqlalchemy import select

    total = 6
    for i in range(total):
        env["add_local"](f"rot{i}.jpg", CONTENT, with_mtime=False)  # mtime 未记录 → 全量哈希
    svc = ScrubService(env["session_factory"], TaskQueue(env["session_factory"]), batch_limit=2)

    for _ in range(total // 2 + 2):
        svc.run()
        with Session(env["engine"]) as s:
            checked = set(
                s.scalars(select(LocalFile.id).where(LocalFile.verified_at.is_not(None))).all()
            )
            if checked == set(range(1, total + 1)):
                break
    assert checked == set(range(1, total + 1))


def test_rotation_wraps_around_when_anchor_is_at_tail(env):
    """锚点之后无剩余 → 回绕队头，scrub 不停摆（每轮仍有 checked>0）。"""
    total = 3
    for i in range(total):
        env["add_local"](f"wrap{i}.jpg", CONTENT, with_mtime=False)
    svc = ScrubService(env["session_factory"], TaskQueue(env["session_factory"]), batch_limit=2)
    checked_counts = [svc.run().checked for _ in range(6)]
    assert all(c > 0 for c in checked_counts)
    assert sum(checked_counts) >= total


def test_trigger_scrub_reentry_guard(tmp_path,monkeypatch):
    """scrub 防重入唯一入口回归：后台运行期间，调度器/Telegram 的同步入口
    （trigger_scrub）与 WebUI 后台入口幂等返回 running，绝不并发第二个 run
    （并发会交错同一 _anchor 键集游标，产生重复修复任务）。"""
    import threading
    import time

    from backend.app.downloads import reports
    from backend.app.service import ServiceContainer

    container = ServiceContainer(db_url=f"sqlite+pysqlite:///{tmp_path/'scrub-guard.db'}")
    release = threading.Event()
    started = threading.Event()
    entries: list[int] = []

    def _slow_run(scrub,factory,data):
        entries.append(1)
        started.set()
        release.wait(5)
        data.update(checked=3, total=3)
        reports.save(factory, data, "SUCCEEDED")
        return data

    monkeypatch.setattr(reports,"run",_slow_run)

    bg = container.trigger_scrub_background()
    assert bg["status"] == "scheduled"
    assert started.wait(5)

    # 运行期间：同步入口（调度器 _monthly_scrub / Telegram _cmd_scrub 路径）幂等
    sync = container.trigger_scrub()
    assert sync["status"] == "running"
    # WebUI 后台入口同样幂等
    assert container.trigger_scrub_background()["status"] == "running"
    assert len(entries) == 1  # 第二个 run 从未启动（防重入生效）

    release.set()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with container._scrub_lock:
            if not container._scrub_running:
                break
        time.sleep(0.05)
    assert container.last_scrub_report is not None
    assert container.last_scrub_report["checked"] == 3
    assert len(entries) == 1

    # 运行结束后同步入口恢复正常执行
    assert container.trigger_scrub()["checked"] == 3
    assert len(entries) == 2


# ---------- 本地索引行的基线建立（SIZE_MATCH → TRANSFER_VERIFIED 升级） ----------


@pytest.fixture()
def indexed_env(env):
    """模拟本地索引产物：无基线（sha256=None / mtime_ns=None）的 SIZE_MATCH 行。"""
    with Session(env["engine"]) as s, s.begin():
        s.add(
            LocalFile(
                resource_id=401, storage_root_id=1, relative_path="indexed.jpg",
                size_bytes=len(CONTENT), sha256=None,
                verify_level=VerifyLevel.SIZE_MATCH.value, state="ACTIVE",
                mtime_ns=None, verified_at=None,
            )
        )
    (env["storage"] / "indexed.jpg").write_bytes(CONTENT)
    return env


def test_indexed_file_promoted_to_transfer_verified(indexed_env):
    """无基线 SIZE_MATCH 行首次 scrub → 流式哈希定基线，升级 TRANSFER_VERIFIED。"""
    report = ScrubService(indexed_env["session_factory"], TaskQueue(indexed_env["session_factory"])).run()
    assert report.promoted == 1
    assert report.corrupt == []
    assert report.repair_task_ids == []
    with Session(indexed_env["engine"]) as s:
        lf = s.get(LocalFile, 1)
        assert lf.verify_level == VerifyLevel.TRANSFER_VERIFIED.value
        assert lf.sha256 == hashlib.sha256(CONTENT).hexdigest()
        assert lf.mtime_ns is not None
        assert lf.verified_at is not None
        assert lf.state == LocalFileState.ACTIVE.value


@pytest.mark.parametrize("recorded", [hashlib.sha256(CONTENT).hexdigest(), hashlib.sha256(b"DIFFERENT").hexdigest()])
def test_recorded_cloud_checksum_changes_nothing(indexed_env, recorded):
    """The first hash is the baseline whatever the cloud value says: a matching one
    does not raise the level, a different one does not condemn the file."""
    with Session(indexed_env["engine"]) as s, s.begin():
        res = s.get(CloudResource, 401)
        res.checksum_algorithm = "sha256"
        res.checksum_value = recorded
        res.checksum_verified_semantics = True  # a legacy row claiming trust
    report = ScrubService(indexed_env["session_factory"], TaskQueue(indexed_env["session_factory"])).run()
    assert (report.promoted, report.corrupt, report.repair_task_ids) == (1, [], [])
    with Session(indexed_env["engine"]) as s:
        lf = s.get(LocalFile, 1)
        assert (lf.verify_level, lf.state) == (VerifyLevel.TRANSFER_VERIFIED.value, "ACTIVE")
    assert (indexed_env["storage"] / "indexed.jpg").read_bytes() == CONTENT


def test_indexed_file_size_changed_since_index_quarantined(indexed_env):
    """索引后磁盘大小变了（与云端 expected_size 不符）→ 内容不可信 → CORRUPT。"""
    (indexed_env["storage"] / "indexed.jpg").write_bytes(b"X" * (len(CONTENT) + 1))
    report = ScrubService(indexed_env["session_factory"], TaskQueue(indexed_env["session_factory"])).run()
    assert report.corrupt == [1]
    assert report.promoted == 0


def test_existing_baseline_behavior_unchanged(indexed_env):
    """已有基线的行：快筛命中 → 不重算不升级（promoted==0，行为回归）。"""
    import os

    disk_mtime = (indexed_env["storage"] / "indexed.jpg").stat().st_mtime_ns
    with Session(indexed_env["engine"]) as s, s.begin():
        lf = s.get(LocalFile, 1)
        lf.sha256 = hashlib.sha256(CONTENT).hexdigest()
        lf.verify_level = VerifyLevel.TRANSFER_VERIFIED.value
        lf.mtime_ns = disk_mtime
    os.utime(indexed_env["storage"] / "indexed.jpg", ns=(disk_mtime, disk_mtime))
    report = ScrubService(indexed_env["session_factory"], TaskQueue(indexed_env["session_factory"])).run()
    assert report.promoted == 0
    assert report.corrupt == []
    assert report.fast_screen_hit == 1  # 走的是快速筛查，不是定基线路径


def test_trusted_checksum_of_other_algorithm_is_not_compared(indexed_env):
    """云端校验值「语义已验证」但算法不是 SHA-256（适配器记录的 Apple fileChecksum 即如此）：
    绝不与本地 SHA-256 摘要逐字符比较——否则全部已有文件会被误判 CORRUPT 并隔离重下。
    此时只按本地哈希定基线（TRANSFER_VERIFIED）。"""
    with Session(indexed_env["engine"]) as s, s.begin():
        res = s.get(CloudResource, 401)
        res.checksum_algorithm = "fileChecksum(hex-of-base64)"
        res.checksum_value = hashlib.sha256(b"some-other-digest-input").hexdigest()[:40]
        res.checksum_verified_semantics = True
    report = ScrubService(indexed_env["session_factory"], TaskQueue(indexed_env["session_factory"])).run()
    assert report.corrupt == []
    assert report.promoted == 1
    with Session(indexed_env["engine"]) as s:
        assert s.get(LocalFile, 1).verify_level == VerifyLevel.TRANSFER_VERIFIED.value


def test_full_report_hashes_past_batch_boundary(env):
    import os

    from backend.app.downloads import reports

    sf = env["session_factory"]
    with sf() as s, s.begin():
        for i in range(1001):
            path = env["storage"] / f"{i}.jpg"
            path.write_bytes(CONTENT)
            s.add(
                LocalFile(
                    resource_id=401,
                    storage_root_id=1,
                    relative_path=path.name,
                    sha256=hashlib.sha256(CONTENT).hexdigest(),
                    size_bytes=len(CONTENT),
                    state="ACTIVE",
                    mtime_ns=path.stat().st_mtime_ns,
                    verify_level="TRANSFER_VERIFIED",
                )
            )
    stamp = path.stat().st_mtime_ns
    path.write_bytes(b"B" * len(CONTENT))
    os.utime(path, ns=(stamp, stamp))
    scrub = ScrubService(sf, TaskQueue(sf))
    fast = reports.run(scrub, sf, reports.begin(sf, "manual", "fast"))
    assert fast["skipped"] == 1001 and fast["hashed"] == 0
    full = reports.run(scrub, sf, reports.begin(sf, "manual", "full"))
    assert full["checked"] == full["hashed"] == 1001
    assert full["corrupt"] == full["issues"] == 1


def test_quarantine_error_not_repaired(env, monkeypatch):
    from pathlib import Path

    from backend.app.downloads import reports

    env["add_local"]("bad.jpg", CONTENT)
    (env["storage"] / "bad.jpg").write_bytes(b"bad")
    monkeypatch.setattr(Path, "rename", lambda *a: (_ for _ in ()).throw(OSError()))
    sf = env["session_factory"]
    data = reports.run(ScrubService(sf, TaskQueue(sf)), sf, reports.begin(sf, "manual", "full"))
    assert data["issues"] == 1 and data["repair_tasks"] == 0
    assert (env["storage"] / "bad.jpg").exists()
