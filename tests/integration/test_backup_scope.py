"""备份范围选择集成测试：库/相簿勾选 → 扫描目标裁剪 → 范围外标记。

fake 语义：5 个个人资产（旅行 2 + 家人 3）+ 共享图库「家庭」2 个资产。
- 默认范围 = 个人图库全部（不含共享图库）
- 相簿模式选中「旅行」+ 共享图库「家庭」→ 仅 4 资产纳入清单/分母
- 取消「家人」后，已下载文件标记 OUT_OF_SCOPE（保留磁盘，绝不删除）
"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.app.adapters.fake.adapter import (
    FakeAdapter,
    FakeAssetSpec,
    FakeFaults,
    FakeResourceSpec,
)
from backend.app.api.app import create_app
from backend.app.persistence.models import LocalFile
from backend.app.service import ServiceContainer


def _spec(i: str, albums: list[str] | None = None) -> FakeAssetSpec:
    return FakeAssetSpec(
        asset_id=f"a{i}",
        resources=[FakeResourceSpec(key=f"r{i}", version="v1", size=512)],
        albums=albums or [],
    )


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ICLOUD_BACKUP_DB", str(tmp_path / "scope.db"))
    photos = tmp_path / "photos"
    photos.mkdir()
    adapter = FakeAdapter(
        [
            _spec("t1", ["旅行"]),
            _spec("t2", ["旅行"]),
            _spec("f1", ["家人"]),
            _spec("f2", ["家人"]),
            _spec("f3", ["家人"]),
        ],
        faults=FakeFaults(require_mfa=True),
        page_size=3,
        shared_libraries={"家庭": [_spec("s1"), _spec("s2")]},
    )
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'scope.db'}",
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


def _wait_tasks_verified(c: TestClient, headers: dict, deadline_s: float = 15) -> dict:
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        tasks = c.get("/api/v1/tasks?limit=200", headers=headers).json()
        if tasks["total"] > 0 and all(t["state"] in ("VERIFIED", "FAILED") for t in tasks["items"]):
            break
        time.sleep(0.2)
    return tasks


def test_personal_none_scope_targets():
    """personal_mode=none：个人图库不进扫描目标；全空范围 = 空目标列表。"""
    from backend.app.domain.backup_scope import parse_scope_config, scope_targets

    cfg = parse_scope_config({"personal_mode": "none", "shared_libraries": ["SharedSync-X"]})
    assert [t.external_library_id for t in scope_targets(cfg)] == ["shared-lib:SharedSync-X"]
    assert scope_targets(parse_scope_config({"personal_mode": "none"})) == []
    # 既有模式不受影响
    assert len(scope_targets(parse_scope_config({"personal_mode": "all"}))) == 1


def test_empty_scope_rejected_by_api(client):
    """一个库都不选的范围被 API 拒绝（400）；none + 共享图库合法。"""
    c, _container, _adapter = client
    headers = login(c)
    r = c.put("/api/v1/scope", json={"personal_mode": "none", "shared_libraries": []}, headers=headers)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "VALIDATION"
    r = c.put(
        "/api/v1/scope",
        json={"personal_mode": "none", "shared_libraries": ["SharedSync-X"]},
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["config"]["personal_mode"] == "none"


def test_fs_browse_endpoint(client):
    """服务端目录浏览：列出子目录、父级导航；相对路径拒绝。"""
    from pathlib import Path as _P

    c, _container, _adapter = client
    login(c)
    root = _P(_container.storage_root_path)
    (root / "子目录A").mkdir()
    (root / ".hidden").mkdir()
    r = c.get("/api/v1/fs/browse")
    assert r.status_code == 200
    body = r.json()
    assert body["path"] == str(root)
    names = [e["name"] for e in body["entries"]]
    assert "子目录A" in names and ".hidden" not in names
    sub = next(e["path"] for e in body["entries"] if e["name"] == "子目录A")
    r = c.get(f"/api/v1/fs/browse?path={sub}")
    assert r.status_code == 200 and r.json()["parent"] == str(root)
    r = c.get("/api/v1/fs/browse?path=relative/path")
    assert r.status_code == 400


def test_fs_mkdir_and_rename(client):
    """目录浏览器内新建/重命名子目录；危险目录名与冲突均拒绝。"""
    from pathlib import Path as _P

    c, _container, _adapter = client
    headers = login(c)
    root = _P(_container.storage_root_path)

    # 新建
    r = c.post("/api/v1/fs/mkdir", json={"path": str(root), "name": "新目录"}, headers=headers)
    assert r.status_code == 200
    created = r.json()["path"]
    assert (root / "新目录").is_dir()
    r = c.get(f"/api/v1/fs/browse?path={created}")
    assert r.status_code == 200  # 新目录可被浏览

    # 重命名
    r = c.put("/api/v1/fs/rename", json={"path": created, "name": "改名的目录"}, headers=headers)
    assert r.status_code == 200
    renamed = r.json()["path"]
    assert (root / "改名的目录").is_dir() and not (root / "新目录").exists()

    # 冲突：重名拒绝
    r = c.post("/api/v1/fs/mkdir", json={"path": str(root), "name": "改名的目录"}, headers=headers)
    assert r.status_code == 409
    r = c.put("/api/v1/fs/rename", json={"path": renamed, "name": "改名的目录"}, headers=headers)
    assert r.status_code == 409

    # 危险目录名：路径分隔符 / 相对引用 / 空名拒绝
    for bad in ["../escape", "a/b", "", "..", "."]:
        r = c.post("/api/v1/fs/mkdir", json={"path": str(root), "name": bad}, headers=headers)
        assert r.status_code == 400, bad
        r = c.put("/api/v1/fs/rename", json={"path": renamed, "name": bad}, headers=headers)
        assert r.status_code == 400, bad

    # 父目录不存在
    r = c.post("/api/v1/fs/mkdir", json={"path": str(root / "不存在"), "name": "x"}, headers=headers)
    assert r.status_code == 404

    # 浏览列表能看到改名后的目录
    r = c.get("/api/v1/fs/browse")
    assert "改名的目录" in [e["name"] for e in r.json()["entries"]]


def test_storage_layout_absolute_paths(client):
    """目录选择框给出的绝对路径：原样保存并路由到各自 StorageRoot。"""
    import tempfile
    from pathlib import Path as _P

    c, container, _adapter = client
    headers = login(c)
    tmp = _P(tempfile.mkdtemp())
    personal = tmp / "我的照片"
    shared = tmp / "共享"
    personal.mkdir()
    shared.mkdir()
    r = c.put(
        "/api/v1/storage-layout",
        json={"personal_dir": str(personal), "shared_dir": str(shared)},
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["config"]["personal_dir"] == str(personal)
    # 布局根解析：个人/共享各自 StorageRoot id
    layout = container.get_layout_config(1)
    assert layout["personal_root_id"] != layout["shared_root_id"]
    from backend.app.persistence.models import StorageRoot
    with container.session_factory() as session:
        pr = session.get(StorageRoot, layout["personal_root_id"])
        sr = session.get(StorageRoot, layout["shared_root_id"])
        assert pr.root_path == str(personal) and sr.root_path == str(shared)


def test_storage_layout_get_put(client):
    """备份目录布局：默认为备份根下的 personal/shared；相对输入按根解析；穿越被清洗。"""
    c, container, _adapter = client
    login(c)
    root = container.storage_root_path.rstrip("/")
    r = c.get("/api/v1/storage-layout")
    assert r.status_code == 200
    body = r.json()
    # 未指定目录 → 存储根本身（绝不发明 personal/shared 默认子目录）
    assert body["personal_dir"] == root
    assert body["shared_dir"] == root
    assert body["dir_structure"] == "year_month"
    headers = {"X-CSRF-Token": c.get("/api/v1/auth/csrf").json()["csrf_token"]}
    r = c.put(
        "/api/v1/storage-layout",
        json={"personal_dir": "我的照片", "shared_dir": "共享"},
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["config"] == {
        "personal_dir": f"{root}/我的照片",
        "shared_dir": f"{root}/共享",
        "dir_structure": "year_month",  # 不传 → 默认 year_month
        "dir_template": "",
    }
    r = c.put(
        "/api/v1/storage-layout",
        json={"personal_dir": "../../escape", "shared_dir": None},
        headers=headers,
    )
    assert r.status_code == 200
    cfg = r.json()["config"]
    # 目录改动对新下载立即生效（下载时实时读布局），无需重新扫描
    assert r.json()["requires_rescan"] is False
    # 穿越 .. 被 sanitize 清洗：落在备份根之下、不含 ..、保留 escape 字样
    assert cfg["personal_dir"].startswith(root)
    assert ".." not in cfg["personal_dir"] and "escape" in cfg["personal_dir"]
    # shared_dir=None → 未指定 → 存储根本身
    assert cfg["shared_dir"] == root


def test_scope_save_auto_pauses_and_start_resumes(client):
    """备份设置真实变更 → 同步自动暂停；显式「开始备份」自动恢复（不会死锁）。"""
    c, container, _adapter = client
    headers = login(c)
    # 范围真实变更 → 自动暂停
    r = c.put(
        "/api/v1/scope",
        json={"personal_mode": "none", "shared_libraries": ["家庭"]},
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["sync_paused"] is True
    assert container.sync_control.is_paused() is True
    # 无变化保存：不重复动作，暂停状态如实回传
    r = c.put(
        "/api/v1/scope",
        json={"personal_mode": "none", "shared_libraries": ["家庭"]},
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["plan_cancelled"] == 0
    assert container.sync_control.is_paused() is True
    # 显式开始同步：即使无成功扫描（409），暂停也已被自动解除（不会点了没反应）
    r = c.post("/api/v1/sync/start", json={}, headers=headers)
    assert r.status_code == 409
    assert container.sync_control.is_paused() is False


def test_storage_layout_dir_structure(client):
    """目录结构设置：flat 可保存并可读回；非法值诚实回退默认 year_month。"""
    c, container, _adapter = client
    headers = login(c)
    r = c.put(
        "/api/v1/storage-layout",
        json={"dir_structure": "flat"},
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["config"]["dir_structure"] == "flat"
    r = c.get("/api/v1/storage-layout")
    assert r.json()["dir_structure"] == "flat"
    # 非法值 → 默认 year_month
    r = c.put("/api/v1/storage-layout", json={"dir_structure": "bogus"}, headers=headers)
    assert r.json()["config"]["dir_structure"] == "year_month"
    # 不传（旧客户端）→ 默认 year_month 语义
    r = c.put("/api/v1/storage-layout", json={}, headers=headers)
    assert r.json()["config"]["dir_structure"] == "year_month"


def _wait_scan_resources(container, deadline_s: float = 10) -> None:
    """扫描是异步的：等资源落库（测试造任务前需要资源行）。"""
    import time

    from backend.app.persistence.models import CloudResource

    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        with container.session_factory() as session:
            if session.scalars(select(CloudResource.id)).first() is not None:
                return
        time.sleep(0.2)
    raise AssertionError("scan produced no resources in time")


def test_scope_unchanged_save_keeps_plan(client):
    """配置没变化的保存：requires_rescan=False，计划不清空。"""
    c, container, _adapter = client
    headers = login(c)
    _auth(c, headers)
    r = c.post("/api/v1/scans", json={}, headers=headers)
    assert r.status_code == 202
    _wait_scan_resources(container)
    # 造一个 PENDING 任务（直接插 DB，模拟积压队列）
    from backend.app.domain.enums import SyncTaskState
    from backend.app.persistence.models import CloudResource, SyncTask

    with container.session_factory() as session:
        resource_id = session.scalars(select(CloudResource.id)).first()
        session.add(SyncTask(resource_id=resource_id, state=SyncTaskState.PENDING.value))
        session.commit()

    r = c.put("/api/v1/scope", json={"personal_mode": "all"}, headers=headers)
    assert r.status_code == 200
    assert r.json()["requires_rescan"] is False
    assert r.json()["plan_cancelled"] == 0
    with container.session_factory() as session:
        assert session.get(SyncTask, 1).state == SyncTaskState.PENDING.value


def test_scope_changed_cancels_whole_plan(client):
    """范围真正变化：整个下载计划清空（含范围内任务，由重扫重建）。"""
    c, container, _adapter = client
    headers = login(c)
    _auth(c, headers)
    r = c.post("/api/v1/scans", json={}, headers=headers)
    assert r.status_code == 202
    _wait_scan_resources(container)
    from backend.app.domain.enums import SyncTaskState
    from backend.app.persistence.models import CloudResource, SyncTask

    with container.session_factory() as session:
        for rid in session.scalars(select(CloudResource.id)).all():
            session.add(SyncTask(resource_id=rid, state=SyncTaskState.PENDING.value))
        session.commit()

    r = c.put(
        "/api/v1/scope",
        json={"personal_mode": "none", "shared_libraries": ["SharedSync-X"]},
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["requires_rescan"] is True
    assert r.json()["plan_cancelled"] > 0
    with container.session_factory() as session:
        states = {t.state for t in session.scalars(select(SyncTask)).all()}
        assert "PENDING" not in states
        assert "CANCELLED" in states


def test_scope_options_endpoint(client):
    c, _container, adapter = client
    headers = login(c)
    r = c.get("/api/v1/scope/options", headers=headers)
    assert r.status_code == 200
    payload = r.json()
    routes = {o["route"] for o in payload["options"]}
    assert "library" in routes
    assert "album:旅行" in routes and "album:家人" in routes
    assert "shared-lib:家庭" in routes
    assert payload["current"]["personal_mode"] == "all"  # 未配置默认全量


def test_album_and_shared_scope_trims_scan(client):
    """相簿 + 共享图库选择：清单/分母只含选中范围。"""
    c, container, _adapter = client
    headers = login(c)
    account_id = _auth(c, headers)

    r = c.put(
        "/api/v1/scope",
        json={
            "account_id": account_id,
            "personal_mode": "albums",
            "personal_albums": ["旅行"],
            "shared_libraries": ["家庭"],
        },
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["requires_rescan"] is True

    r = c.post("/api/v1/scans", json={}, headers=headers)
    assert r.status_code == 202
    runs = r.json()["scan_runs"]
    assert set(runs.keys()) == {
        f"{account_id}:primary-library",
        f"{account_id}:shared-lib:家庭",
    }

    # 扫描只产清单；显式同步才生成计划并入队
    r = c.post("/api/v1/sync/start", json={}, headers=headers)
    assert r.status_code == 202
    tasks = _wait_tasks_verified(c, headers)
    # 旅行 2 + 家庭 2 = 4 个资源；家人 3 个不在范围内
    assert tasks["total"] == 4

    status = c.get("/api/v1/status", headers=headers).json()
    assert status["completion"]["denominators"]["resources"] == 4


def test_out_of_scope_marking_keeps_files(client):
    """取消勾选后：已下载文件标记 OUT_OF_SCOPE（state），文件保留不删除。"""
    c, container, _adapter = client
    headers = login(c)
    account_id = _auth(c, headers)

    # 第一次：默认范围（个人图库全部 5 资产）扫描并下载完成
    r = c.post("/api/v1/scans", json={}, headers=headers)
    assert r.status_code == 202
    r = c.post("/api/v1/sync/start", json={}, headers=headers)
    assert r.status_code == 202
    _wait_tasks_verified(c, headers)
    with container.session_factory() as session:
        active = session.scalars(
            select(LocalFile).where(LocalFile.state == "ACTIVE")
        ).all()
        assert len(active) == 5
        paths_before = {f.relative_path for f in active}

    # 第二次：只选「旅行」→ 3 个非旅行资产标记范围外
    r = c.put(
        "/api/v1/scope",
        json={
            "account_id": account_id,
            "personal_mode": "albums",
            "personal_albums": ["旅行"],
            "shared_libraries": [],
        },
        headers=headers,
    )
    assert r.status_code == 200
    r = c.post("/api/v1/scans", json={}, headers=headers)
    assert r.status_code == 202
    r = c.post("/api/v1/sync/start", json={}, headers=headers)
    assert r.status_code == 202
    _wait_tasks_verified(c, headers)

    with container.session_factory() as session:
        files = session.scalars(select(LocalFile)).all()
        assert len(files) == 5  # 文件记录一个不少
        out = [f for f in files if f.state == "OUT_OF_SCOPE"]
        assert len(out) == 3
        # 磁盘上的文件本体不受影响（路径集合不变 = 未删除任何文件）
        assert {f.relative_path for f in files} == paths_before

    # 完成判定按新范围：分母只有旅行的 2 个资源
    status = c.get("/api/v1/status", headers=headers).json()
    assert status["completion"]["denominators"]["resources"] == 2


def test_ever_started_persistence_and_label_semantics(client):
    """ever_started：从未启动同步时 status 报 sync_ever_started=false ——
    前端据此显示「开始备份」而非「恢复备份」（即使自动暂停已置位）；
    sync/start 成功（计划非空）才置位并跨重启持久；409 路径不置位。"""
    c, container, _adapter = client
    headers = login(c)

    # 从未启动：pause 置位但 ever_started 仍 false（自动暂停 ≠ 曾启动）
    r = c.post("/api/v1/sync/pause", headers=headers)
    assert r.status_code == 200
    st = c.get("/api/v1/status", headers=headers).json()
    assert st["sync_paused"] is True
    assert st["sync_ever_started"] is False

    # 无成功扫描的 sync/start → 409，不置位
    r = c.post("/api/v1/sync/start", json={}, headers=headers)
    assert r.status_code == 409
    st = c.get("/api/v1/status", headers=headers).json()
    assert st["sync_ever_started"] is False

    # 直接在容器层模拟一次成功启动（真实 start 需 COMPLETE 扫描装配，
    # 已由其他用例覆盖；此处聚焦持久化语义）后置位 + 落库
    container.mark_sync_started()
    st = c.get("/api/v1/status", headers=headers).json()
    assert st["sync_ever_started"] is True

    # 跨重启持久：新容器（同 DB）读回 KV
    from backend.app.service.core import ServiceContainer
    url = str(container.session_factory.kw["bind"].url)
    container2 = ServiceContainer(db_url=url)
    assert container2.sync_control.ever_started is True
