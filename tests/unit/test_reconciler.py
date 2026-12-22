"""Reconciler 单元测试：spec §7 差异分类矩阵 + 磁盘核验 + 幂等入队。"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from backend.app.domain.enums import DiffResultType, VerifyLevel
from backend.app.jobs.queue import TaskQueue
from backend.app.persistence.db import _set_sqlite_pragmas
from backend.app.persistence.models import (
    Account,
    Base,
    CloudAsset,
    CloudResource,
    Library,
    LocalFile,
    ScanAsset,
    ScanAssetResource,
    ScanRun,
    StorageRoot,
)


@pytest.fixture()
def env(tmp_path):
    eng = create_engine(f"sqlite+pysqlite:///{tmp_path/'r.db'}")
    event.listen(eng, "connect", _set_sqlite_pragmas)
    Base.metadata.create_all(eng)
    storage = tmp_path / "photos"
    storage.mkdir()
    with Session(eng) as s, s.begin():
        s.add(Account(id=1, opaque_account_key="t"))
        s.add(Library(id=1, account_id=1, external_library_id="l"))
        s.add(StorageRoot(id=1, label="photos", root_path=str(storage)))
        s.flush()

        def resource(rid, key, version="v1", role="original_image", size=100, checksum_semantics=False):
            s.add(
                CloudResource(
                    id=rid, library_id=1, external_resource_key=key, version_key=version,
                    role=role, expected_size=size, checksum_verified_semantics=checksum_semantics,
                )
            )

        # 五个场景资源 + 旧版本资源（VERSION_CHANGED 用）
        resource(201, "res-missing")
        resource(202, "res-verified")
        resource(203, "res-size")
        resource(204, "res-corrupt")
        resource(205, "res-unverified")
        resource(206, "res-version-old", version="v1")
        resource(207, "res-version-old", version="v2")
        resource(208, "res-strict")
        s.flush()

        s.add(
            ScanRun(
                id=1, library_id=1, policy_version="policy-v1", state="COMPLETE",
                started_at=datetime.now(UTC), finished_at=datetime.now(UTC),
                observed_unique_count=8, terminal_observed=True, coverage_state="COMPLETE_OBSERVED",
            )
        )
        s.flush()

        def asset(aid, external_id):
            s.add(CloudAsset(id=aid, library_id=1, external_asset_id=external_id))
            s.add(ScanAsset(scan_id=1, asset_id=aid))

        asset(1, "a1"); asset(2, "a2"); asset(3, "a3"); asset(4, "a4"); asset(5, "a5")
        asset(6, "a6"); asset(7, "a7"); asset(8, "a8")

        for rid, aid in [(201, 1), (202, 2), (203, 3), (204, 4), (205, 5), (206, 6), (207, 7), (208, 8)]:
            s.add(ScanAssetResource(scan_id=1, asset_id=aid, resource_id=rid, required=True))

        def local(rid, rel, size, level):
            s.add(
                LocalFile(
                    resource_id=rid, storage_root_id=1, relative_path=rel,
                    size_bytes=size, verify_level=level, state="ACTIVE",
                )
            )
            (storage / rel).write_bytes(b"x" * size)  # 磁盘文件与 DB 一致

        local(202, "verified.jpg", 100, VerifyLevel.TRANSFER_VERIFIED.value)
        local(203, "size.jpg", 55, VerifyLevel.TRANSFER_VERIFIED.value)
        local(204, "corrupt.jpg", 100, VerifyLevel.CORRUPT.value)
        local(205, "unv.jpg", 100, VerifyLevel.SIZE_MATCH.value)
        local(206, "old.jpg", 100, VerifyLevel.TRANSFER_VERIFIED.value)  # v1 旧版本文件
    return {"engine": eng, "session_factory": sessionmaker(bind=eng, expire_on_commit=False), "storage": storage}


def result_of(plan, rid):
    return next(r for r in plan.results if r.resource_id == rid)


def test_diff_matrix(env):
    from backend.app.reconciliation.reconciler import Reconciler

    rec = Reconciler(env["session_factory"], TaskQueue(env["session_factory"]))
    plan = rec.build_plan(1)
    by_result = {}
    for r in plan.results:
        by_result.setdefault(r.result, []).append(r.external_resource_key)

    assert sorted(by_result[DiffResultType.MISSING]) == ["res-missing", "res-strict"]
    # res-version-old 的 v1 文件存在且达标 → VERIFIED（旧版本保留不受新版本影响）
    assert sorted(by_result[DiffResultType.VERIFIED]) == ["res-verified", "res-version-old"]
    assert by_result[DiffResultType.SIZE_MISMATCH] == ["res-size"]
    assert by_result[DiffResultType.CORRUPT] == ["res-corrupt"]
    assert by_result[DiffResultType.UNVERIFIED] == ["res-unverified"]
    assert by_result[DiffResultType.VERSION_CHANGED] == ["res-version-old"]


def test_db_says_verified_but_file_gone(env):
    """T10/T06 精神：不信任 DB —— 磁盘文件被移除后必须判 MISSING。"""
    from backend.app.reconciliation.reconciler import Reconciler

    (env["storage"] / "verified.jpg").unlink()
    rec = Reconciler(env["session_factory"], TaskQueue(env["session_factory"]))
    plan = rec.build_plan(1)
    r = result_of(plan, 202)
    assert r.result == DiffResultType.MISSING
    assert "file gone" in r.detail


def test_disk_size_mismatch_treated_missing(env):
    """磁盘文件大小与 DB 记录不符 → 视为不可信 → MISSING（重新下载）。"""
    from backend.app.reconciliation.reconciler import Reconciler

    (env["storage"] / "verified.jpg").write_bytes(b"x" * 99)
    rec = Reconciler(env["session_factory"], TaskQueue(env["session_factory"]))
    plan = rec.build_plan(1)
    assert result_of(plan, 202).result == DiffResultType.MISSING


def test_plan_enqueue_idempotent(env):
    from backend.app.reconciliation.reconciler import Reconciler

    queue = TaskQueue(env["session_factory"])
    rec = Reconciler(env["session_factory"], queue)
    plan1 = rec.build_plan(1)
    ids1 = sorted(r.task_id for r in plan1.results if r.task_id)
    plan2 = rec.build_plan(1)
    ids2 = sorted(r.task_id for r in plan2.results if r.task_id)
    assert ids1 == ids2  # T14：重复计划无重复活动任务


def test_strict_mode_requires_verified_checksum(env):
    from backend.app.reconciliation.reconciler import Reconciler

    # res-verified 只到 TRANSFER_VERIFIED；严格模式要求 REMOTE_HASH_VERIFIED
    # 而 res-verified 的云端 checksum 语义未验证 → 必须 UNVERIFIED 而非 VERIFIED
    rec = Reconciler(
        env["session_factory"], TaskQueue(env["session_factory"]), strict_mode=True
    )
    plan = rec.build_plan(1)
    r = result_of(plan, 202)
    assert r.result == DiffResultType.UNVERIFIED


def test_refuses_failed_scan(env):
    from backend.app.reconciliation.reconciler import Reconciler

    with Session(env["engine"]) as s, s.begin():
        run = s.get(ScanRun, 1)
        run.state = "INCOMPLETE"
    rec = Reconciler(env["session_factory"], TaskQueue(env["session_factory"]))
    with pytest.raises(ValueError, match="refusing"):
        rec.build_plan(1)


def test_t17_remote_removed_kept_not_deleted(env):
    """T17：云端删除的资源 → 仅标记 REMOTE_REMOVED，本地文件默认保留。"""
    from backend.app.reconciliation.reconciler import Reconciler

    # res-removed(209) 有本地文件但不在扫描 1 内 → remote removed
    with Session(env["engine"]) as s, s.begin():
        s.add(
            CloudResource(
                id=209, library_id=1, external_resource_key="res-removed", version_key="v1",
                role="original_image", expected_size=100,
            )
        )
        s.flush()  # 父行先落
        s.add(
            LocalFile(
                resource_id=209, storage_root_id=1, relative_path="removed.jpg",
                size_bytes=100, verify_level="TRANSFER_VERIFIED", state="ACTIVE",
            )
        )
    (env["storage"] / "removed.jpg").write_bytes(b"x" * 100)

    rec = Reconciler(env["session_factory"], TaskQueue(env["session_factory"]))
    plan = rec.build_plan(1)
    assert 209 in plan.remote_removed_resource_ids
    # 本地文件仍在磁盘与数据库，未被删除
    assert (env["storage"] / "removed.jpg").exists()
    from backend.app.domain.enums import DiffResultType

    assert all(
        r.resource_id != 209 or r.result != DiffResultType.MISSING for r in plan.results
    )
    # 也不产生针对它的下载任务
    assert 209 not in plan.task_resource_ids  # 不产生针对已删除资源的下载任务


def test_remote_removed_scoped_to_library_multi_account(env):
    """多账号隔离（审计 B1）：账号 B(库 2) 的本地资源绝不进账号 A 库 1 的
    远端删除判定——修好前 B 的资源会被误标 REMOTE_REMOVED（数据安全级）。"""
    from sqlalchemy import select

    from backend.app.reconciliation.reconciler import Reconciler

    with Session(env["engine"]) as s, s.begin():
        s.add(Account(id=2, opaque_account_key="t2"))
        s.add(Library(id=2, account_id=2, external_library_id="l2"))
        s.flush()  # 无 relationship，父行需先落
        s.add(
            CloudResource(
                id=301, library_id=2, external_resource_key="res-b", version_key="v1",
                role="original_image", expected_size=100,
            )
        )
        s.flush()  # 父行先落
        s.add(
            LocalFile(
                resource_id=301, storage_root_id=1, relative_path="b.jpg",
                size_bytes=100, verify_level="TRANSFER_VERIFIED", state="ACTIVE",
            )
        )
    (env["storage"] / "b.jpg").write_bytes(b"x" * 100)

    rec = Reconciler(env["session_factory"], TaskQueue(env["session_factory"]))
    plan = rec.build_plan(1)  # 账号 A 库 1 的扫描
    assert 301 not in plan.remote_removed_resource_ids
    # B 的 local_file 完全不受影响
    with Session(env["engine"]) as s:
        lf = s.scalars(select(LocalFile).where(LocalFile.resource_id == 301)).one()
        assert lf.state == "ACTIVE"


def test_remote_removed_same_account_still_marked(env):
    """同库历史资源（有本地文件、不在当前扫描）仍正常标记 REMOTE_REMOVED。"""
    from backend.app.reconciliation.reconciler import Reconciler

    with Session(env["engine"]) as s, s.begin():
        s.add(Account(id=2, opaque_account_key="t2"))
        s.add(Library(id=2, account_id=2, external_library_id="l2"))
        s.flush()  # 无 relationship，父行需先落
        s.add(
            CloudResource(
                id=209, library_id=1, external_resource_key="res-removed", version_key="v1",
                role="original_image", expected_size=100,
            )
        )
        s.flush()  # 父行先落
        s.add(
            LocalFile(
                resource_id=209, storage_root_id=1, relative_path="removed.jpg",
                size_bytes=100, verify_level="TRANSFER_VERIFIED", state="ACTIVE",
            )
        )
        s.add(
            CloudResource(
                id=302, library_id=2, external_resource_key="res-b2", version_key="v1",
                role="original_image", expected_size=100,
            )
        )
        s.add(
            LocalFile(
                resource_id=302, storage_root_id=1, relative_path="b2.jpg",
                size_bytes=100, verify_level="TRANSFER_VERIFIED", state="ACTIVE",
            )
        )
    (env["storage"] / "removed.jpg").write_bytes(b"x" * 100)
    (env["storage"] / "b2.jpg").write_bytes(b"x" * 100)

    plan = Reconciler(env["session_factory"], TaskQueue(env["session_factory"])).build_plan(1)
    assert plan.remote_removed_resource_ids == [209]  # 库 1 历史资源，不含库 2 的 302


def test_indexed_file_awaiting_verification_not_requeued(env):
    """本地索引命中（SIZE_MATCH、无哈希基线、文件在盘且大小一致）→ 不排队下载：
    由后台哈希核验定基线；核验通过后按 VERIFIED 跳过。"""
    from backend.app.reconciliation.reconciler import Reconciler

    rec = Reconciler(env["session_factory"], TaskQueue(env["session_factory"]))
    plan = rec.build_plan(1)
    r = result_of(plan, 205)
    assert r.result == DiffResultType.UNVERIFIED
    assert r.task_id is None
    assert 205 not in plan.task_resource_ids

    # 后台核验完成（有基线、升级 TRANSFER_VERIFIED）→ VERIFIED
    import hashlib

    from sqlalchemy import select

    with Session(env["engine"]) as s, s.begin():
        lf = s.scalars(select(LocalFile).where(LocalFile.resource_id == 205)).one()
        lf.sha256 = hashlib.sha256(b"x" * 100).hexdigest()
        lf.verify_level = VerifyLevel.TRANSFER_VERIFIED.value
    plan = rec.build_plan(1)
    assert result_of(plan, 205).result == DiffResultType.VERIFIED


def test_indexed_file_gone_from_disk_still_requeued(env):
    """索引记录在、文件已不在盘上 → 仍按 MISSING 下载（跳过只对盘上真实存在的文件）。"""
    (env["storage"] / "unv.jpg").unlink()
    from backend.app.reconciliation.reconciler import Reconciler

    rec = Reconciler(env["session_factory"], TaskQueue(env["session_factory"]))
    plan = rec.build_plan(1)
    assert result_of(plan, 205).result == DiffResultType.MISSING
    assert 205 in plan.task_resource_ids
