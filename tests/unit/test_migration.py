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
    assert counts.content_verified == 1  # IMG_0001：checksum 一致
    assert counts.ambiguous == 1  # IMG_0003：多个候选
    assert counts.unmatched == 1  # unknown.png

    with Session(env["engine"]) as s:
        cands = s.scalars(select(MigrationCandidate)).all()
        by_path = {c.relative_path: c for c in cands}
        # 逐条可追溯：匹配等级 + 理由
        assert by_path["2023/01 January/IMG_0001.JPG"].match_level == MatchLevel.CONTENT_VERIFIED.value
        assert "checksum matched" in by_path["2023/01 January/IMG_0001.JPG"].reason
        assert by_path["IMG_0002.JPG"].match_level == MatchLevel.HEURISTIC.value
        assert by_path["IMG_0002.JPG"].resource_id == 502
        assert by_path["IMG_0003.JPG"].match_level == MatchLevel.AMBIGUOUS.value
        assert by_path["unknown.png"].match_level == MatchLevel.UNVERIFIED.value
        # 未验证候选全部处于 DISCOVERED，等用户确认
        assert all(
            c.state == "DISCOVERED" for c in cands if c.match_level != MatchLevel.CONTENT_VERIFIED.value
        )


def test_t09_same_name_size_never_strong_verified(env):
    """同名同大小但内容不同 → 不强验证（若云端 checksum 验证过则判歧义）。"""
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
    assert counts.ambiguous == 1  # 名+大小相同但内容不同 → 歧义，不强验证
    assert counts.content_verified == 0
    with Session(env["engine"]) as s:
        cand = s.scalars(
            select(MigrationCandidate).where(MigrationCandidate.relative_path == "IMG_0004.JPG")
        ).first()
        assert cand.match_level == MatchLevel.AMBIGUOUS.value


def test_apply_only_content_verified(env):
    seed_files(env)
    scanner = LegacyDirectoryScanner(env["session_factory"], str(env["legacy"]))
    scanner.preview()
    with Session(env["engine"]) as s:
        all_ids = [c.id for c in s.scalars(select(MigrationCandidate)).all()]

    # 纳管请求包含全部候选 —— 但只有 CONTENT_VERIFIED 会被应用
    applied = scanner.apply_confirmed(all_ids, storage_root_id=1)
    assert applied == 1
    with Session(env["engine"]) as s:
        lf = s.scalars(select(LocalFile)).all()
        assert len(lf) == 1
        assert lf[0].resource_id == 501
        assert lf[0].verify_level == "REMOTE_HASH_VERIFIED"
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
