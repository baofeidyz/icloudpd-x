"""备份目录占用快照：扫描本地索引时量出目录实际占用，经 /api/v1/status 供仪表盘展示。

背景：「已下载体积」按云端记录的文件大小计算，天然不会超过云端总量；目录里那些
不属于当前 iCloud 图库的文件此前完全不可见（只数了个数、没量体积、也没存）。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend.app.adapters.fake.adapter import FakeAdapter, FakeAssetSpec, FakeResourceSpec
from backend.app.api.app import create_app
from backend.app.service import ServiceContainer
from backend.app.service.scanning import DISK_USAGE_SETTING_PREFIX


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("ICLOUD_BACKUP_DB", str(tmp_path / "disk.db"))
    photos = tmp_path / "photos"
    photos.mkdir()
    adapter = FakeAdapter(
        [
            FakeAssetSpec("a1", resources=[FakeResourceSpec("r1", "v1", size=300)]),
            FakeAssetSpec("a2", resources=[FakeResourceSpec("r2", "v1", size=400)]),
        ],
        page_size=10,
    )
    adapter._auth = "AUTHENTICATED"
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'disk.db'}",
        adapter=adapter,
        storage_root_path=str(photos),
    )
    container.bootstrap_account()
    app = create_app(container)
    with TestClient(app) as c:
        c.post("/api/v1/auth/setup", json={"password": "correct horse"})
        yield c, container, photos


def _write(root, rel: str, size: int) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)


def test_status_reports_disk_usage_after_scan(env):
    c, container, photos = env
    _write(photos, "2024/03/r1.jpg", 300)  # 图库内：匹配本次扫描目标集
    _write(photos, "2024/03/r2.jpg", 400)  # 图库内
    _write(photos, "2024/03/other.jpg", 5000)  # 图库外
    _write(photos, "family/vacation.mp4", 7000)  # 图库外
    _write(photos, "2024/03/.part-token-r9.jpg", 80000)  # 下载临时文件：不计入

    # 扫描前：没有快照
    assert c.get("/api/v1/status").json()["disk_usage"] == []

    assert container.start_scan() is not None

    usage = c.get("/api/v1/status").json()["disk_usage"]
    assert len(usage) == 1
    u = usage[0]
    assert u["storage_root_id"] == 1 and u["account_ids"] == [1]
    assert (u["files"], u["bytes"]) == (4, 12700)
    assert (u["in_scope_files"], u["in_scope_bytes"]) == (2, 700)
    assert (u["outside_files"], u["outside_bytes"]) == (2, 12000)
    assert u["scanned_at"]
    assert [d for d in container.disk_usage_snapshot()] == usage


def test_rescan_refreshes_snapshot_after_files_removed(env):
    c, container, photos = env
    _write(photos, "r1.jpg", 300)
    _write(photos, "junk.bin", 9000)
    container.start_scan()
    assert c.get("/api/v1/status").json()["disk_usage"][0]["outside_bytes"] == 9000

    (photos / "junk.bin").unlink()
    container.start_scan()

    u = c.get("/api/v1/status").json()["disk_usage"][0]
    assert (u["files"], u["bytes"], u["outside_files"], u["outside_bytes"]) == (1, 300, 0, 0)


def test_snapshot_survives_restart(env):
    """快照落 settings 表：重启（新建容器）后仍可读。"""
    _c, container, photos = env
    _write(photos, "r1.jpg", 300)
    _write(photos, "junk.bin", 9000)
    container.start_scan()

    with container.session_factory() as session:
        from backend.app.persistence.models import Setting

        rows = [r.key for r in session.query(Setting).all() if r.key.startswith(DISK_USAGE_SETTING_PREFIX)]
    assert rows == [f"{DISK_USAGE_SETTING_PREFIX}1"]
