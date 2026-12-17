"""目录结构集成测试：备份设置目录即最终目录 + 按拍摄时间年/月两级目录。

- year_month：新下载落盘为 <目录>/<年>/<月>/<文件>；
- 共享图库不再自动新建 <图库名> 子目录，选定目录就是最终落盘目录；
- flat（默认）：平铺在目录根部；拍摄时间缺失的资产诚实平铺，不猜测。
"""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app.adapters.fake.adapter import (
    FakeAdapter,
    FakeAssetSpec,
    FakeFaults,
    FakeResourceSpec,
)
from backend.app.api.app import create_app
from backend.app.service import ServiceContainer


def _spec(i: str, created_at: datetime | None) -> FakeAssetSpec:
    return FakeAssetSpec(
        asset_id=f"a{i}",
        resources=[FakeResourceSpec(key=f"r{i}", version="v1", size=512)],
        created_at=created_at,
    )


# 正午本地时间：不受任何时区换算影响，年/月断言确定性成立
MARCH = datetime(2024, 3, 5, 12, 0).astimezone()
NOVEMBER = datetime(2023, 11, 20, 12, 0).astimezone()
NO_DATE = None


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ICLOUD_BACKUP_DB", str(tmp_path / "structure.db"))
    photos = tmp_path / "photos"
    photos.mkdir()
    adapter = FakeAdapter(
        [
            _spec("p1", MARCH),
            _spec("p2", NO_DATE),
            _spec("x1", NOVEMBER),
        ],
        faults=FakeFaults(require_mfa=True),
        page_size=3,
        shared_libraries={"家庭": [_spec("s1", NOVEMBER), _spec("s2", NO_DATE)]},
    )
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'structure.db'}",
        adapter=adapter,
        storage_root_path=str(photos),
    )
    container.bootstrap_account()
    app = create_app(container)
    with TestClient(app) as c:
        yield c, container, adapter


def login(c: TestClient) -> dict:
    r = c.post("/api/v1/auth/setup", json={"password": "correct horse"})
    assert r.status_code == 200
    return {"X-CSRF-Token": r.json()["csrf_token"]}


def _auth(c: TestClient, headers: dict) -> int:
    r = c.post(
        "/api/v1/accounts",
        json={"username": "a@example.com", "password": "pw", "domain": "com"},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    account_id = r.json()["account_id"]
    deadline = time.monotonic() + 5
    while (
        c.get("/api/v1/auth/status", headers=headers).json()["state"] == "CONNECTING"
        and time.monotonic() < deadline
    ):
        time.sleep(0.01)
    r = c.post("/api/v1/auth/mfa", json={"code": "123456", "account_id": account_id}, headers=headers)
    assert r.status_code == 200
    return account_id


def _wait_tasks_verified(c: TestClient, headers: dict, deadline_s: float = 15) -> None:
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        tasks = c.get("/api/v1/tasks?limit=200", headers=headers).json()
        if tasks["total"] > 0 and all(t["state"] in ("VERIFIED", "FAILED") for t in tasks["items"]):
            return
        time.sleep(0.2)
    raise AssertionError("tasks not all terminal in time")


def _scan_and_sync(c: TestClient, headers: dict) -> None:
    r = c.post("/api/v1/scans", json={}, headers=headers)
    assert r.status_code == 202, r.text
    r = c.post("/api/v1/sync/start", json={}, headers=headers)
    assert r.status_code == 202, r.text
    _wait_tasks_verified(c, headers)


def test_year_month_layout_and_no_library_subdir(client, tmp_path):
    """year_month 布局：按拍摄时间落 年/月 两级；共享图库直接落选定目录。"""

    c, container, _adapter = client
    headers = login(c)
    _auth(c, headers)

    personal = tmp_path / "out-personal"
    shared = tmp_path / "out-shared"
    personal.mkdir()
    shared.mkdir()
    r = c.put(
        "/api/v1/storage-layout",
        json={
            "personal_dir": str(personal),
            "shared_dir": str(shared),
            "dir_structure": "year_month",
        },
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["config"]["dir_structure"] == "year_month"

    # 勾选共享图库「家庭」（默认范围仅个人图库）
    r = c.put(
        "/api/v1/scope",
        json={"personal_mode": "all", "shared_libraries": ["家庭"]},
        headers=headers,
    )
    assert r.status_code == 200

    _scan_and_sync(c, headers)

    # 个人图库：3 月资产落 2024/03；无拍摄时间的 p2 诚实平铺在目录根部
    march = list((personal / "2024" / "03").glob("*")) if (personal / "2024" / "03").exists() else []
    assert len(march) == 1, f"expected 1 file under 2024/03, got {march}"
    root_files = [p for p in personal.iterdir() if p.is_file()]
    assert len(root_files) == 1, f"expected dateless asset flat at root, got {root_files}"

    # 共享图库：直接落选定目录（2023/11），没有任何「家庭」子目录
    assert not (shared / "家庭").exists()
    november = list((shared / "2023" / "11").glob("*")) if (shared / "2023" / "11").exists() else []
    assert len(november) == 1, f"expected 1 file under shared 2023/11, got {november}"
    assert not (shared / "2024").exists()

    # 无拍摄时间的共享资产 s2 同样平铺在共享目录根部
    shared_root_files = [p for p in shared.iterdir() if p.is_file()]
    assert len(shared_root_files) == 1, f"expected dateless shared asset flat, got {shared_root_files}"


def test_custom_template_roundtrip_and_download(client, tmp_path):
    """自定义模板：API 往返 + 按 {year}/{month}/{day} 落盘；非法模板诚实回退平铺。"""
    c, container, _adapter = client
    headers = login(c)
    _auth(c, headers)

    personal = tmp_path / "out-personal"
    shared = tmp_path / "out-shared"
    personal.mkdir()
    shared.mkdir()

    # 合法模板：API 往返保真
    r = c.put(
        "/api/v1/storage-layout",
        json={
            "personal_dir": str(personal),
            "shared_dir": str(shared),
            "dir_structure": "custom",
            "dir_template": "{year}/{year}-{month}",
        },
        headers=headers,
    )
    assert r.status_code == 200
    cfg = r.json()["config"]
    assert cfg["dir_structure"] == "custom"
    assert cfg["dir_template"] == "{year}/{year}-{month}"
    r = c.get("/api/v1/storage-layout", headers=headers)
    assert r.json()["dir_template"] == "{year}/{year}-{month}"

    # 非法模板（含静态层）→ 后端拒绝，持久化为 ""（诚实回退平铺）
    r = c.put(
        "/api/v1/storage-layout",
        json={
            "personal_dir": str(personal),
            "shared_dir": str(shared),
            "dir_structure": "custom",
            "dir_template": "{year}/静态",
        },
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["config"]["dir_template"] == ""

    # 恢复合法模板后扫描下载
    r = c.put(
        "/api/v1/storage-layout",
        json={
            "personal_dir": str(personal),
            "shared_dir": str(shared),
            "dir_structure": "custom",
            "dir_template": "{year}/{year}-{month}",
        },
        headers=headers,
    )
    assert r.status_code == 200
    # 勾选共享图库（默认范围仅个人图库）
    r = c.put(
        "/api/v1/scope",
        json={"personal_mode": "all", "shared_libraries": ["家庭"]},
        headers=headers,
    )
    assert r.status_code == 200
    _scan_and_sync(c, headers)

    # MARCH = 2024-03 → 2024/2024-03；NOVEMBER = 2023-11 → 2023/2023-11（个人 x1 + 共享 s1）
    assert len(list((personal / "2024" / "2024-03").glob("*"))) == 1
    assert len(list((personal / "2023" / "2023-11").glob("*"))) == 1
    assert len(list((shared / "2023" / "2023-11").glob("*"))) == 1
    # 无拍摄时间的 p2/s2 平铺在目录根部
    assert len([p for p in personal.iterdir() if p.is_file()]) == 1
    assert len([p for p in shared.iterdir() if p.is_file()]) == 1


def test_layout_changed_cancels_plan(client, tmp_path):
    """目录真正变化：下载计划清空（plan_cancelled）；无变化的保存不清空。"""
    c, container, _adapter = client
    headers = login(c)
    _auth(c, headers)

    from sqlalchemy import select

    from backend.app.domain.enums import SyncTaskState
    from backend.app.persistence.models import CloudResource, SyncTask

    personal = tmp_path / "out-personal"
    shared = tmp_path / "out-shared"
    personal.mkdir()
    shared.mkdir()

    # 先把目标布局存好（显式 flat，此刻还没有任务，无所谓清空）
    r = c.put(
        "/api/v1/storage-layout",
        json={"personal_dir": str(personal), "shared_dir": str(shared), "dir_structure": "flat"},
        headers=headers,
    )
    assert r.status_code == 200

    # 再扫描产生资源，并手工造 PENDING 任务模拟积压
    r = c.post("/api/v1/scans", json={}, headers=headers)
    assert r.status_code == 202
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with container.session_factory() as session:
            if session.scalars(select(CloudResource.id)).first() is not None:
                break
        time.sleep(0.2)
    else:
        raise AssertionError("scan produced no resources in time")
    with container.session_factory() as session:
        for rid in session.scalars(select(CloudResource.id)).all():
            session.add(SyncTask(resource_id=rid, state=SyncTaskState.PENDING.value))
        session.commit()

    # 无变化保存（同样的目录 + flat 结构）：计划不动
    r = c.put(
        "/api/v1/storage-layout",
        json={"personal_dir": str(personal), "shared_dir": str(shared), "dir_structure": "flat"},
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["plan_cancelled"] == 0

    # 有变化保存（换目录结构）：计划清空
    r = c.put(
        "/api/v1/storage-layout",
        json={"personal_dir": str(personal), "shared_dir": str(shared), "dir_structure": "year_month"},
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["plan_cancelled"] > 0
    assert r.json()["requires_rescan"] is False
    with container.session_factory() as session:
        states = {t.state for t in session.scalars(select(SyncTask)).all()}
        assert states == {"CANCELLED"}


def test_flat_layout_no_subdirs(client, tmp_path):
    """显式 flat：全部文件平铺在目录根部，无年/月、无图库名子目录。"""
    c, container, _adapter = client
    headers = login(c)
    _auth(c, headers)

    personal = tmp_path / "out-personal"
    shared = tmp_path / "out-shared"
    personal.mkdir()
    shared.mkdir()
    r = c.put(
        "/api/v1/storage-layout",
        json={"personal_dir": str(personal), "shared_dir": str(shared), "dir_structure": "flat"},
        headers=headers,
    )
    assert r.status_code == 200

    # 勾选共享图库「家庭」（默认范围仅个人图库）
    r = c.put(
        "/api/v1/scope",
        json={"personal_mode": "all", "shared_libraries": ["家庭"]},
        headers=headers,
    )
    assert r.status_code == 200

    _scan_and_sync(c, headers)

    def _files(root: Path) -> set[str]:
        return {p.name for p in root.rglob("*") if p.is_file()}

    # 3 个个人资产全部平铺；没有任何子目录
    assert len(_files(personal)) == 3
    assert not list(personal.glob("*/*"))
    # 共享图库资产直接在共享目录根部，无「家庭」子目录
    assert not (shared / "家庭").exists()
    assert len(_files(shared)) == 2
