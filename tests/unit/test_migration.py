"""迁移测试：T15（dry-run 可追溯、歧义保持未验证）+ T09（同名同大小不强验证）+ 路径安全。"""

from __future__ import annotations

import hashlib

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from backend.app.domain.enums import MatchLevel
from backend.app.migration.scanner import LegacyDirectoryScanner
from backend.app.persistence.db import _set_sqlite_pragmas
from backend.app.persistence.models import (
    Account,
    Base,
    CloudResource,
    Library,
    LocalFile,
    MigrationCandidate,
    StorageRoot,
)

CLOUD_BYTES = b"CLOUD-CONTENT" * 20
LEGACY_BYTES = b"CLOUD-CONTENT" * 20  # 与云端一致
DIFFERENT_BYTES = b"TOTALLY-DIFFERENT" * 16  # 同名同大小不同内容


@pytest.fixture()
def env(tmp_path):
    eng = create_engine(f"sqlite+pysqlite:///{tmp_path/'m.db'}")
    event.listen(eng, "connect", _set_sqlite_pragmas)
    Base.metadata.create_all(eng)
    legacy = tmp_path / "legacy"
    (legacy / "2023" / "01 January").mkdir(parents=True)
    photos = tmp_path / "photos"
    photos.mkdir()
    with Session(eng) as s, s.begin():
        s.add(Account(id=1, opaque_account_key="t"))
        s.add(Library(id=1, account_id=1, external_library_id="l"))
        s.add(StorageRoot(id=1, label="photos", root_path=str(photos)))
        s.flush()

        def res(rid, key, name, size, semantics=False, checksum=None):
            s.add(
                CloudResource(
                    id=rid, library_id=1, external_resource_key=key, version_key="v1",
                    role="original_image", original_filename=name, expected_size=size,
                    checksum_algorithm="sha256" if semantics else None,
                    checksum_value=checksum,
                    checksum_verified_semantics=semantics,
                )
            )

        # verified.pdf：内容与旧文件一致（checksum 已验证语义）
        res(501, "res-verified", "IMG_0001.JPG", len(CLOUD_BYTES),
            semantics=True, checksum=hashlib.sha256(CLOUD_BYTES).hexdigest())
        # heuristic.jpg：云端 checksum 未验证语义
        res(502, "res-heuristic", "IMG_0002.JPG", len(DIFFERENT_BYTES))
        # ambiguous：两个同 名+大小 候选
        res(503, "res-amb-a", "IMG_0003.JPG", 256)
        res(504, "res-amb-b", "IMG_0003.JPG", 256)
    return {
        "engine": eng,
        "session_factory": sessionmaker(bind=eng, expire_on_commit=False),
        "legacy": legacy,
        "photos": photos,
    }


def seed_files(env):
    (env["legacy"] / "2023" / "01 January" / "IMG_0001.JPG").write_bytes(LEGACY_BYTES)
    (env["legacy"] / "IMG_0002.JPG").write_bytes(DIFFERENT_BYTES)  # 与云端 502 名+大小一致但无强验证
    (env["legacy"] / "IMG_0003.JPG").write_bytes(b"x" * 256)
    (env["legacy"] / "unknown.png").write_bytes(b"no-match")


def test_t15_dry_run_traceable(env):
    seed_files(env)
    scanner = LegacyDirectoryScanner(env["session_factory"], str(env["legacy"]))
    counts = scanner.preview()
    assert counts.total_files == 4
    assert counts.content_verified == 0  # iCloud's checksum cannot be compared with the bytes
    assert counts.matched == 2  # IMG_0001 and IMG_0002: unique name+size matches
    assert counts.ambiguous == 1  # IMG_0003：多个候选
    assert counts.unmatched == 1  # unknown.png

    with Session(env["engine"]) as s:
        cands = s.scalars(select(MigrationCandidate)).all()
        by_path = {c.relative_path: c for c in cands}
        # 逐条可追溯：匹配等级 + 理由
        assert by_path["2023/01 January/IMG_0001.JPG"].match_level == MatchLevel.HEURISTIC.value
        assert by_path["2023/01 January/IMG_0001.JPG"].resource_id == 501
        assert "next scrub" in by_path["2023/01 January/IMG_0001.JPG"].reason
        assert by_path["IMG_0002.JPG"].match_level == MatchLevel.HEURISTIC.value
        assert by_path["IMG_0002.JPG"].resource_id == 502
        assert by_path["IMG_0003.JPG"].match_level == MatchLevel.AMBIGUOUS.value
        assert by_path["unknown.png"].match_level == MatchLevel.UNVERIFIED.value
        # 未验证候选全部处于 DISCOVERED，等用户确认
    assert all(c.state == "DISCOVERED" for c in cands)


def test_same_name_size_is_only_a_heuristic_match(env):
    """Same name and size but different bytes cannot be told apart: never claimed as content."""
    (env["legacy"] / "IMG_0004.JPG").write_bytes(DIFFERENT_BYTES)
    with Session(env["engine"]) as s, s.begin():
        s.add(
            CloudResource(
                id=505, library_id=1, external_resource_key="res-t09", version_key="v1",
                role="original_image", original_filename="IMG_0004.JPG",
                expected_size=len(DIFFERENT_BYTES),
                checksum_algorithm="sha256",
                checksum_value=hashlib.sha256(CLOUD_BYTES).hexdigest(),  # 与实际文件不同
                checksum_verified_semantics=True,
            )
        )
    scanner = LegacyDirectoryScanner(env["session_factory"], str(env["legacy"]))
    counts = scanner.preview()
    assert counts.content_verified == 0
    assert (counts.matched, counts.ambiguous, counts.unmatched) == (1, 0, 0)
    with Session(env["engine"]) as s:
        cand = s.scalars(
            select(MigrationCandidate).where(MigrationCandidate.relative_path == "IMG_0004.JPG")
        ).first()
        assert cand.match_level == MatchLevel.HEURISTIC.value


def test_apply_adopts_only_candidates_left_by_an_older_version(env):
    """New previews never claim content equality, so nothing is adopted from them.
    A candidate an older version did claim is still adopted, as a hash baseline."""
    seed_files(env)
    scanner = LegacyDirectoryScanner(env["session_factory"], str(env["legacy"]))
    scanner.preview()
    with Session(env["engine"]) as s:
        all_ids = [c.id for c in s.scalars(select(MigrationCandidate)).all()]
    assert scanner.apply_confirmed(all_ids, storage_root_id=1) == 0

    with Session(env["engine"]) as s, s.begin():
        legacy = s.scalar(
            select(MigrationCandidate).where(MigrationCandidate.relative_path.like("%IMG_0001.JPG"))
        )
        legacy.match_level = MatchLevel.CONTENT_VERIFIED.value
    applied = scanner.apply_confirmed(all_ids, storage_root_id=1)
    assert applied == 1
    with Session(env["engine"]) as s:
        lf = s.scalars(select(LocalFile)).all()
        assert len(lf) == 1
        assert lf[0].resource_id == 501
        assert lf[0].verify_level == "TRANSFER_VERIFIED"
        assert lf[0].sha256 == hashlib.sha256(LEGACY_BYTES).hexdigest()
        assert lf[0].relative_path == "2023/01 January/IMG_0001.JPG"
    # 原文件仍在原地（不移动不删除）
    assert (env["legacy"] / "2023" / "01 January" / "IMG_0001.JPG").exists()


def test_symlink_and_traversal_rejected(env):
    seed_files(env)
    outside = env["legacy"].parent / "outside-secret.txt"
    outside.write_text("secret")
    link = env["legacy"] / "link.txt"
    link.symlink_to(outside)
    (env["legacy"] / "sub").mkdir(exist_ok=True)
    inner_link = env["legacy"] / "sub" / "escape"
    inner_link.symlink_to(env["legacy"].parent)

    scanner = LegacyDirectoryScanner(env["session_factory"], str(env["legacy"]))
    files = list(scanner.iter_files())
    names = [f.name for f in files]
    assert "link.txt" not in names
    assert "outside-secret.txt" not in names
    assert all("escape" not in str(f) for f in files)


def test_multi_root_candidates_isolated(env):
    """多账号/多 root 隔离（审计 B4）：两个 legacy root 各自 preview，
    相同 relative_path 产生两条独立候选；root2 的陈旧清理不删 root1 的候选。"""
    root1 = env["legacy"]
    root2 = env["legacy"].parent / "legacy2"
    root2.mkdir(parents=True, exist_ok=True)
    # 两 root 顶层放同名文件 → relative_path 完全相同（旧实现会互相覆盖 upsert、
    # 互相误删候选；修复后按 (legacy_root, relative_path) 独立存两行）
    seed_files(env)  # root1: IMG_0001/2/3 + unknown.png
    (root2 / "IMG_0002.JPG").write_bytes(DIFFERENT_BYTES)  # 与 root1 同路径同名

    s1 = LegacyDirectoryScanner(env["session_factory"], str(root1))
    s2 = LegacyDirectoryScanner(env["session_factory"], str(root2))
    counts1 = s1.preview()
    assert counts1.matched == 2
    with Session(env["engine"]) as s:
        roots = {c.legacy_root for c in s.scalars(select(MigrationCandidate)).all()}
    assert roots == {str(root1)}

    s2.preview()
    with Session(env["engine"]) as s:
        rows = s.scalars(select(MigrationCandidate)).all()
        keys = {(c.legacy_root, c.relative_path) for c in rows}
    # 同 relative_path 两行独立存在，互不覆盖
    assert (str(root1), "IMG_0002.JPG") in keys
    assert (str(root2), "IMG_0002.JPG") in keys
    assert sum(1 for c in rows if c.relative_path == "IMG_0002.JPG") == 2

    # root2 重扫（文件已消失）→ 仅 root2 的陈旧候选被清理，root1 不动
    (root2 / "IMG_0002.JPG").unlink()
    (root2 / "new.JPG").write_bytes(b"n" * 10)
    s2.preview()
    with Session(env["engine"]) as s:
        paths_r1 = {
            c.relative_path
            for c in s.scalars(select(MigrationCandidate)).all()
            if c.legacy_root == str(root1)
        }
        paths_r2 = {
            c.relative_path
            for c in s.scalars(select(MigrationCandidate)).all()
            if c.legacy_root == str(root2)
        }
    assert paths_r1 == {"2023/01 January/IMG_0001.JPG", "IMG_0002.JPG", "IMG_0003.JPG", "unknown.png"}
    assert paths_r2 == {"new.JPG"}


def test_apply_rejects_candidate_from_other_root(env):
    """跨 root apply 防护：候选 id 属于其他 legacy root 时不产生 local_file。"""
    root1 = env["legacy"]
    root2 = env["legacy"].parent / "legacy2b"
    root2.mkdir(parents=True, exist_ok=True)
    seed_files(env)
    s1 = LegacyDirectoryScanner(env["session_factory"], str(root1))
    s1.preview()

    # 用 root2 的 scanner 实例去 apply root1 的候选 id → 必须全部拒绝
    with Session(env["engine"]) as s:
        ids = [c.id for c in s.scalars(select(MigrationCandidate)).all()]
    applied = LegacyDirectoryScanner(env["session_factory"], str(root2)).apply_confirmed(ids, storage_root_id=1)
    assert applied == 0
    with Session(env["engine"]) as s:
        assert s.scalars(select(LocalFile)).all() == []


def test_streaming_hash_matches_reference(env):
    """流式分块哈希与整读结果一致。"""
    import hashlib as _h

    from backend.app.migration.scanner import _sha256_of_file

    p = env["legacy"] / "big.bin"
    payload = CLOUD_BYTES * 997  # ~274KB，跨多块边界
    p.write_bytes(payload)
    assert _sha256_of_file(p) == _h.sha256(payload).hexdigest()
