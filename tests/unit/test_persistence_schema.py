"""持久化层测试：pragma 生效、schema 建立成功、约束生效（含部分唯一索引）。"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.app.persistence.db import _set_sqlite_pragmas
from backend.app.persistence.models import (
    Account,
    Base,
    CloudAsset,
    CloudResource,
    Library,
    SyncTask,
)


@pytest.fixture()
def engine(tmp_path):
    eng = create_engine(f"sqlite+pysqlite:///{tmp_path/'t.db'}")
    event.listen(eng, "connect", _set_sqlite_pragmas)
    Base.metadata.create_all(eng)
    with Session(eng) as session:
        session.add(Account(id=1, opaque_account_key="test-account"))
        session.commit()
    return eng


def test_pragmas_applied(engine):
    with engine.connect() as conn:
        assert conn.execute(text("PRAGMA journal_mode")).scalar() == "wal"
        assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1


def test_create_all_creates_tables(engine):
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        ).scalars().all()
    for table in (
        "account",
        "library",
        "scan_run",
        "scan_page",
        "cloud_asset",
        "cloud_resource",
        "scan_asset",
        "scan_asset_resource",
        "local_file",
        "sync_task",
        "task_attempt",
        "migration_candidate",
        "settings",
        "storage_root",
    ):
        assert table in rows, f"missing table {table}"


def test_cloud_asset_unique_per_library(engine):
    with Session(engine) as session:
        lib = Library(account_id=1, external_library_id="primary")
        session.add(lib)
        session.flush()
        session.add(CloudAsset(library_id=lib.id, external_asset_id="A1"))
        session.flush()
        lib_id = lib.id
    with pytest.raises(IntegrityError):
        with Session(engine) as session, session.begin():
            session.add(CloudAsset(library_id=lib_id, external_asset_id="A1"))


def test_only_one_active_task_per_resource(engine):
    with Session(engine) as session:
        session.add(Library(id=1, account_id=1, external_library_id="l"))
        session.flush()
        session.add(
            CloudResource(
                id=1,
                library_id=1,
                external_resource_key="k",
                version_key="v",
                role="original_image",
            )
        )
        session.add(SyncTask(id=1, resource_id=1, state="PENDING"))
        session.commit()

        # 同一资源第二个活动任务必须被部分唯一索引拒绝
        session.add(SyncTask(id=2, resource_id=1, state="DOWNLOADING"))
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

        # 终态任务不受活动约束
        session.add(SyncTask(id=3, resource_id=1, state="VERIFIED"))
        session.commit()
        states = session.scalars(select(SyncTask.state).order_by(SyncTask.id)).all()
        assert states == ["PENDING", "VERIFIED"]
