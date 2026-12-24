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
    for expected in ("scan_run", "cloud_asset", "cloud_resource", "sync_task", "local_file", "cleanup_claim"):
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
