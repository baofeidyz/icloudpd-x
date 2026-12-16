"""数据库引擎工厂与连接 pragma。

spec §5：启用 foreign_keys、WAL、busy_timeout，短事务。
数据库必须位于本地可靠文件系统（严禁 SMB/NFS）——由部署文档与启动检查保证。
"""

from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy import Engine, create_engine, event

DEFAULT_DB_PATH = "/database/icloud_backup.db"


def resolve_db_url(db_path: str | None = None) -> str:
    path = db_path or os.environ.get("ICLOUD_BACKUP_DB", DEFAULT_DB_PATH)
    return f"sqlite+pysqlite:///{Path(path)}"


def _set_sqlite_pragmas(dbapi_conn, _record) -> None:  # noqa: ANN001
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA busy_timeout=5000")
    cur.execute("PRAGMA synchronous=NORMAL")
    cur.close()


def create_db_engine(db_url: str | None = None) -> Engine:
    engine = create_engine(
        db_url or resolve_db_url(),
        connect_args={"check_same_thread": False, "timeout": 10},
    )
    event.listen(engine, "connect", _set_sqlite_pragmas)
    return engine
