"""本地索引文件的默认后台哈希核验：扫描/启动触发，逐批定基线直到清零。"""

from __future__ import annotations

import hashlib
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.domain.enums import VerifyLevel
from backend.app.persistence.models import Account, CloudResource, Library, LocalFile, StorageRoot
from backend.app.service.core import ServiceContainer


def _container(tmp_path):
    return ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'v.db'}",
        storage_root_path=str(tmp_path / "photos"),
    )


def _seed(container, tmp_path, count):
    storage = tmp_path / "photos"
    storage.mkdir(exist_ok=True)
    with container.session_factory() as s, s.begin():
        s.add(Account(id=1, opaque_account_key="t"))
        s.add(Library(id=1, account_id=1, external_library_id="l"))
        s.add(StorageRoot(id=1, label="photos", root_path=str(storage)))
        s.flush()
        for i in range(count):
            content = f"file-{i}".encode() * 64
            (storage / f"legacy_{i}.jpg").write_bytes(content)
            s.add(CloudResource(
                id=1000 + i, library_id=1, external_resource_key=f"k{i}", version_key="v1",
                role="original_image", original_filename=f"legacy_{i}.jpg", expected_size=len(content),
            ))
            s.add(LocalFile(
                resource_id=1000 + i, storage_root_id=1, relative_path=f"legacy_{i}.jpg",
                size_bytes=len(content), sha256=None,
                verify_level=VerifyLevel.SIZE_MATCH.value, state="ACTIVE", mtime_ns=None,
            ))


def _wait_idle(container, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not container.verification_running():
            return
        time.sleep(0.05)
    raise AssertionError("background verification did not finish")


def test_loop_promotes_all_pending_files_across_batches(tmp_path, monkeypatch):
    monkeypatch.setenv("VERIFY_BATCH_PAUSE_S", "0")
    c = _container(tmp_path)
    _seed(c, tmp_path, 7)  # > 一批，验证跨批续跑
    assert c.pending_verification_count() == 7
    container = c
    container.scrub.batch_limit = 3
    assert container.start_background_verification()["status"] == "scheduled"
    _wait_idle(container)
    assert container.pending_verification_count() == 0
    with Session(container.session_factory.kw["bind"]) as s:
        rows = s.scalars(select(LocalFile)).all()
    assert len(rows) == 7
    assert {r.verify_level for r in rows} == {VerifyLevel.TRANSFER_VERIFIED.value}
    assert all(r.sha256 == hashlib.sha256((tmp_path / "photos" / r.relative_path).read_bytes()).hexdigest()
               for r in rows)
    # 清零后再触发：不起线程
    assert container.start_background_verification()["status"] == "idle"


def test_nothing_pending_starts_nothing(tmp_path):
    c = _container(tmp_path)
    assert c.start_background_verification()["status"] == "idle"
    assert c.verification_running() is False
