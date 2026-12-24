"""迁移 API 集成测试：preview 走 LegacyDirectoryScanner 落库候选；apply 只纳管强验证候选。

夹具思路沿用 tests/unit/test_migration.py，但走 API 层（认证/CSRF/错误结构）。
"""

from __future__ import annotations

import hashlib

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.app.adapters.fake.adapter import FakeAdapter
from backend.app.api.app import create_app
from backend.app.persistence.models import CloudResource, Library, LocalFile, MigrationCandidate
from backend.app.service import ServiceContainer

CLOUD_BYTES = b"CLOUD-CONTENT" * 20
DIFFERENT_BYTES = b"TOTALLY-DIFFERENT" * 16


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("ICLOUD_BACKUP_DB", str(tmp_path / "mig.db"))
    legacy = tmp_path / "legacy"
    (legacy / "2023" / "01 January").mkdir(parents=True)
    photos = tmp_path / "photos"
    photos.mkdir()

    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'mig.db'}",
        adapter=FakeAdapter([], page_size=10),
        storage_root_path=str(photos),
    )
    container.bootstrap_account()
    with container.session_factory() as session, session.begin():
        library = session.scalars(select(Library)).first()

        def res(rid, key, name, size, semantics=False, checksum=None):
            session.add(
                CloudResource(
                    id=rid, library_id=library.id, external_resource_key=key, version_key="v1",
                    role="original_image", original_filename=name, expected_size=size,
                    checksum_algorithm="sha256" if semantics else None,
                    checksum_value=checksum,
                    checksum_verified_semantics=semantics,
                )
            )

        res(501, "res-verified", "IMG_0001.JPG", len(CLOUD_BYTES),
            semantics=True, checksum=hashlib.sha256(CLOUD_BYTES).hexdigest())
        res(502, "res-heuristic", "IMG_0002.JPG", len(DIFFERENT_BYTES))

    (legacy / "2023" / "01 January" / "IMG_0001.JPG").write_bytes(CLOUD_BYTES)  # same bytes as the cloud
    (legacy / "IMG_0002.JPG").write_bytes(DIFFERENT_BYTES)  # HEURISTIC（语义未验证）
    (legacy / "unknown.png").write_bytes(b"no-match")  # UNVERIFIED

    app = create_app(container)
    with TestClient(app) as client:
        yield client, container, legacy


def login(c: TestClient) -> dict:
    r = c.post("/api/v1/auth/setup", json={"password": "correct horse"})
    assert r.status_code == 200
    return {"X-CSRF-Token": r.json()["csrf_token"]}


def test_unauthenticated_preview_rejected(env):
    c, _, _ = env
    assert c.post("/api/v1/migrations/preview", json={"path": "/x"}).status_code == 401


def test_preview_scans_and_persists_candidates(env):
    c, container, legacy = env
    headers = login(c)
    r = c.post("/api/v1/migrations/preview", json={"path": str(legacy)}, headers=headers)
    assert r.status_code == 202
    body = r.json()
    assert body["status"] == "preview_complete"
    assert body["migration_id"].startswith("mig-")
    assert body["counts"]["total_files"] == 3
    assert body["counts"]["content_verified"] == 0  # iCloud's checksum is never compared
    assert body["counts"]["matched"] == 2
    assert body["counts"]["unmatched"] == 1

    by_path = {c["relative_path"]: c for c in body["candidates"]}
    assert by_path["2023/01 January/IMG_0001.JPG"]["match_level"] == "HEURISTIC"
    assert by_path["2023/01 January/IMG_0001.JPG"]["resource_id"] == 501
    assert by_path["IMG_0002.JPG"]["match_level"] == "HEURISTIC"
    assert by_path["unknown.png"]["match_level"] == "UNVERIFIED"

    # 候选持久化在 migration_candidate 表
    with container.session_factory() as session:
        rows = session.scalars(select(MigrationCandidate)).all()
        assert len(rows) == 3


def as_left_by_an_older_version(container, path_suffix):
    """Mark one stored candidate the way an older version recorded a verified match."""
    with container.session_factory() as session, session.begin():
        cand = session.scalar(
            select(MigrationCandidate).where(MigrationCandidate.relative_path.like(f"%{path_suffix}"))
        )
        cand.match_level = "CONTENT_VERIFIED"
        return cand.id


def test_apply_adopts_only_what_an_older_version_verified_via_api(env):
    c, container, legacy = env
    headers = login(c)
    preview = c.post(
        "/api/v1/migrations/preview", json={"path": str(legacy)}, headers=headers
    ).json()
    migration_id = preview["migration_id"]

    r = c.post(f"/api/v1/migrations/{migration_id}/apply", json={}, headers=headers)
    assert r.status_code == 202
    assert r.json()["applied"] == 0  # nothing from a new preview claims content equality

    as_left_by_an_older_version(container, "IMG_0001.JPG")
    r = c.post(
        f"/api/v1/migrations/{migration_id}/apply", json={}, headers=headers
    )
    assert r.status_code == 202
    body = r.json()
    assert body["status"] == "applied"
    assert body["applied"] == 1  # only that one; the heuristic match stays where it is

    with container.session_factory() as session:
        local_files = session.scalars(select(LocalFile)).all()
        assert len(local_files) == 1
        assert local_files[0].resource_id == 501
        # A hash baseline of this file, not a claim that it equals the cloud.
        assert local_files[0].verify_level == "TRANSFER_VERIFIED"
        # 原文件不移动不删除
        assert (legacy / "2023" / "01 January" / "IMG_0001.JPG").exists()


def test_apply_with_candidate_id_subset(env):
    c, container, legacy = env
    headers = login(c)
    preview = c.post(
        "/api/v1/migrations/preview", json={"path": str(legacy)}, headers=headers
    ).json()
    verified_id = as_left_by_an_older_version(container, "IMG_0001.JPG")
    # 显式传入全部候选 id —— 仍只有强验证被纳管（T15/T09 语义在 apply 内兜底）
    all_ids = [c["id"] for c in preview["candidates"]]
    r = c.post(
        f"/api/v1/migrations/{preview['migration_id']}/apply",
        json={"candidate_ids": all_ids, "storage_root_id": 1},
        headers=headers,
    )
    assert r.status_code == 202
    assert r.json()["applied"] == 1
    _ = verified_id


def test_apply_unknown_migration_id_404(env):
    c, _, _ = env
    headers = login(c)
    r = c.post("/api/v1/migrations/mig-does-not-exist/apply", headers=headers)
    assert r.status_code == 404


def test_apply_bad_storage_root_400(env):
    c, _, legacy = env
    headers = login(c)
    preview = c.post(
        "/api/v1/migrations/preview", json={"path": str(legacy)}, headers=headers
    ).json()
    r = c.post(
        f"/api/v1/migrations/{preview['migration_id']}/apply",
        json={"storage_root_id": 999},
        headers=headers,
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "VALIDATION"
