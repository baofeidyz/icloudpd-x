"""数据库迁移测试：Alembic 升级链在全新库上可用，且与模型一致。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import sqlalchemy as sa

ROOT = Path(__file__).resolve().parents[2]


def test_alembic_upgrade_head_fresh_db(tmp_path, monkeypatch):
    import os

    db = tmp_path / "mig.db"
    env = {**os.environ, "ICLOUD_BACKUP_DB": str(db)}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    engine = sa.create_engine(f"sqlite+pysqlite:///{db}")
    tables = set(sa.inspect(engine).get_table_names())
    engine.dispose()
    for expected in ("scan_run", "cloud_asset", "cloud_resource", "sync_task", "local_file", "cleanup_claim", "library_cursor", "edit_commit", "unedited_asset", "verification_run", "verification_finding"):
        assert expected in tables


def test_alembic_upgrade_preserves_data(tmp_path):
    """升级不丢数据：0001 建库 + 插入 + 升级 0002 → 数据仍在。"""
    import os
    import subprocess

    db = tmp_path / "mig2.db"
    env = {**os.environ, "ICLOUD_BACKUP_DB": str(db)}
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "0001_initial"],
                   cwd=ROOT, env=env, capture_output=True)
    engine = sa.create_engine(f"sqlite+pysqlite:///{db}")
    with engine.begin() as conn:
        conn.execute(
            sa.text("INSERT INTO account (opaque_account_key, auth_state) VALUES ('k', 'NOT_CONFIGURED')")
        )
    engine.dispose()
    result = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                            cwd=ROOT, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    engine = sa.create_engine(f"sqlite+pysqlite:///{db}")
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT COUNT(*) FROM account")).scalar() == 1
        cols = {c["name"] for c in sa.inspect(engine).get_columns("cloud_asset")}
        assert "expected_roles_json" in cols
    engine.dispose()


NEW_TABLES = ("edit_commit", "library_cursor", "unedited_asset", "verification_finding", "verification_run")


def test_upgrade_from_0004_keeps_rows_and_round_trips(tmp_path):
    """A database last written by the previous release upgrades cleanly and can go back."""
    import os
    import subprocess

    from backend.app.persistence.models import (
        Account,
        CloudAsset,
        CloudResource,
        Library,
        LocalFile,
        ScanRun,
        StorageRoot,
        SyncTask,
    )

    db = tmp_path / "mig4.db"
    env = {**os.environ, "ICLOUD_BACKUP_DB": str(db)}

    def alembic(*args):
        result = subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=ROOT, env=env, capture_output=True, text=True,
        )
        assert result.returncode == 0, result.stderr

    def counts(engine):
        with engine.connect() as conn:
            return {
                table: conn.execute(sa.text(f"SELECT COUNT(*) FROM {table}")).scalar()
                for table in ("account", "library", "scan_run", "cloud_asset", "cloud_resource",
                              "local_file", "sync_task", *NEW_TABLES)
                if table in set(sa.inspect(engine).get_table_names())
            }

    alembic("upgrade", "0004_cleanup_claim")
    engine = sa.create_engine(f"sqlite+pysqlite:///{db}")
    with engine.begin() as conn:
        # A fresh install builds every table from the current models. A database
        # written by the previous release does not have the newer ones yet.
        for table in NEW_TABLES:
            conn.execute(sa.text(f"DROP TABLE {table}"))
        conn.execute(Account.__table__.insert().values(id=1, opaque_account_key="k"))
        conn.execute(Library.__table__.insert().values(id=1, account_id=1, external_library_id="L"))
        conn.execute(ScanRun.__table__.insert().values(
            id=1, library_id=1, policy_version="p", state="COMPLETE", manifest_digest="d",
        ))
        conn.execute(StorageRoot.__table__.insert().values(id=1, label="root", root_path="/tmp/x"))
        conn.execute(CloudAsset.__table__.insert().values(id=1, library_id=1, external_asset_id="a"))
        conn.execute(CloudResource.__table__.insert().values(
            id=1, library_id=1, external_resource_key="k:v", version_key="v", role="original_image",
        ))
        conn.execute(LocalFile.__table__.insert().values(
            id=1, resource_id=1, storage_root_id=1, relative_path="a.jpg",
        ))
        conn.execute(SyncTask.__table__.insert().values(id=1, resource_id=1, state="VERIFIED"))
    before = counts(engine)
    assert before == {"account": 1, "library": 1, "scan_run": 1, "cloud_asset": 1,
                      "cloud_resource": 1, "local_file": 1, "sync_task": 1}

    alembic("upgrade", "head")
    engine.dispose()
    engine = sa.create_engine(f"sqlite+pysqlite:///{db}")
    assert set(NEW_TABLES) <= set(sa.inspect(engine).get_table_names())
    assert counts(engine) == {**before, **{t: 0 for t in NEW_TABLES}}
    with engine.begin() as conn:
        assert conn.execute(sa.text("PRAGMA foreign_keys=ON"))
        assert conn.execute(sa.text("PRAGMA foreign_key_check")).all() == []
        conn.execute(sa.text(
            "INSERT INTO library_cursor VALUES (1, 1, 's', 'delta-x', '2026-12-24', '2026-12-24', 'full', 0)"
        ))
        conn.execute(sa.text(
            "INSERT INTO edit_commit (root_id, resource_id, relative_path, digest, size, state)"
            " VALUES (1, 1, 'a.jpg', 'd', 1, 'CURRENT')"
        ))
        conn.execute(sa.text(
            "INSERT INTO verification_run (source, state, summary) VALUES ('manual', 'SUCCEEDED', '{}')"
        ))
    alembic("upgrade", "head")  # already there: nothing to do, nothing broken
    assert counts(engine)["edit_commit"] == 1

    # Going back loses exactly the new kinds of records and nothing else.
    alembic("downgrade", "0004_cleanup_claim")
    engine.dispose()
    engine = sa.create_engine(f"sqlite+pysqlite:///{db}")
    assert counts(engine) == before
    alembic("upgrade", "head")
    engine.dispose()
    engine = sa.create_engine(f"sqlite+pysqlite:///{db}")
    assert counts(engine) == {**before, **{t: 0 for t in NEW_TABLES}}
    engine.dispose()
