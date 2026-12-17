"""多账号体系集成测试：账号注册、逐账号认证、逐账号扫描、聚合完成判定。

fake adapter 为共享实例（演示语义）：两个账号各自拥有独立的 library 与
存储根，资源按 (library, key, version, role) 天然隔离。
"""

from __future__ import annotations

import time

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


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ICLOUD_BACKUP_DB", str(tmp_path / "multi.db"))
    photos = tmp_path / "photos"
    photos.mkdir()
    adapter = FakeAdapter(
        [
            FakeAssetSpec(
                asset_id=f"a{i}",
                resources=[FakeResourceSpec(key=f"r{i}", version="v1", size=512)],
            )
            for i in range(5)
        ],
        faults=FakeFaults(require_mfa=True),
        page_size=3,
    )
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'multi.db'}",
        adapter=adapter,
        storage_root_path=str(photos),
    )
    container.bootstrap_account()
    app = create_app(container)
    with TestClient(app) as c:
        yield c, container


def login(c: TestClient) -> dict:
    r = c.post("/api/v1/auth/setup", json={"password": "correct horse"})
    assert r.status_code == 200
    return {"X-CSRF-Token": r.json()["csrf_token"]}


def _auth_account(c: TestClient, headers: dict, username: str) -> None:
    """注册 + MFA 全流程到 AUTHENTICATED。"""
    r = c.post(
        "/api/v1/accounts",
        json={"username": username, "password": "pw", "domain": "com"},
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
    r = c.post(
        "/api/v1/auth/mfa", json={"code": "123456", "account_id": account_id}, headers=headers
    )
    assert r.status_code == 200
    return account_id


def test_layout_defaults_keep_accounts_separate(client):
    """回归防护：两个账号的默认布局目录必须互相独立（曾因共享目录导致跨账号覆盖）。"""
    c, container = client
    headers = login(c)
    r = c.post(
        "/api/v1/auth/icloud",
        json={"username": "a@example.com", "password": "pw"},
        headers=headers,
    )
    assert r.status_code == 200
    r = c.post(
        "/api/v1/accounts",
        json={"username": "b@example.com", "password": "pw", "domain": "com"},
        headers=headers,
    )
    assert r.status_code == 201
    aid_b = r.json()["account_id"]
    la = container.get_layout_config(1)
    lb = container.get_layout_config(aid_b)
    assert la["personal_dir"] != lb["personal_dir"]
    assert la["shared_dir"] != lb["shared_dir"]


def test_account_list_hides_unbound_placeholder(client):
    """bootstrap 占位账号（display_name=None）不出现在清单：UI 等同「无账号」。"""
    c, _container = client
    headers = login(c)
    # 尚未输入任何 Apple ID → 清单为空（WebUI 隐藏账号模块的依据）
    assert c.get("/api/v1/accounts", headers=headers).json()["accounts"] == []
    # 走一遍登录后占位账号原地绑定，清单出现该账号
    r = c.post(
        "/api/v1/accounts",
        json={"username": "a@example.com", "password": "pw", "domain": "com"},
        headers=headers,
    )
    assert r.status_code == 201
    accounts = c.get("/api/v1/accounts", headers=headers).json()["accounts"]
    assert len(accounts) == 1
    assert accounts[0]["display_name"] == "a***@example.com"


def test_two_accounts_full_pipeline(client):
    c, container = client
    headers = login(c)

    # 主账号（bootstrap 默认账号）认证
    r = c.post(
        "/api/v1/auth/icloud",
        json={"username": "a@example.com", "password": "pw"},
        headers=headers,
    )
    assert r.status_code == 200
    deadline = time.monotonic() + 5
    while (
        c.get("/api/v1/auth/status", headers=headers).json()["state"] == "CONNECTING"
        and time.monotonic() < deadline
    ):
        time.sleep(0.01)
    c.post("/api/v1/auth/mfa", json={"code": "123456"}, headers=headers)

    # 新增第二个账号
    _auth_account(c, headers, "b@example.com")

    accounts = c.get("/api/v1/accounts", headers=headers).json()["accounts"]
    assert len(accounts) == 2
    assert all(a["auth_state"] == "AUTHENTICATED" for a in accounts)
    # 第二账号有脱敏 display_name，无明文 Apple ID
    names = {a["display_name"] for a in accounts}
    assert "b***@example.com" in names
    assert all("b@example.com" not in (a["display_name"] or "") for a in accounts)

    # 逐账号扫描（fake 共享实例 → 两账号各自的 library/存储根各得一份资源）
    r = c.post("/api/v1/scans", json={}, headers=headers)
    assert r.status_code == 202
    runs = r.json()["scan_runs"]
    assert len(runs) == 2
    assert r.json()["scan_run_id"] is not None

    # 扫描只产清单；显式同步 → 计划 → 下载 → 校验
    r = c.post("/api/v1/sync/start", json={}, headers=headers)
    assert r.status_code == 202
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        tasks = c.get("/api/v1/tasks?limit=200", headers=headers).json()
        if tasks["total"] > 0 and all(
            t["state"] in ("VERIFIED", "FAILED") for t in tasks["items"]
        ):
            break
        time.sleep(0.2)
    assert tasks["total"] >= 10  # 两账号 × 5 资源
    assert all(t["state"] == "VERIFIED" for t in tasks["items"])

    status = c.get("/api/v1/status", headers=headers).json()
    assert len(status["accounts"]) == 2
    assert status["completion"]["denominators"]["resources"] >= 10
    assert status["completion"]["factors"]["coverage_ok"] is True

    # 每账号独立完成判定
    for entry in status["accounts"]:
        assert entry["completion"]["factors"]["coverage_ok"] is True

    # 扫描实时进度（终态摘要保留）与环形日志（WebUI 进度面板数据源）
    progress = status["scan_progress"]
    assert len(progress) == 2
    assert all(p["phase"] == "done" and p["state"] == "COMPLETE" for p in progress)
    assert all(p["pages_done"] > 0 and p["observed_unique"] == 5 for p in progress)
    logs = c.get("/api/v1/scans/logs?after_seq=0&limit=500", headers=headers).json()
    seqs = [e["seq"] for e in logs["entries"]]
    assert seqs and seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    assert logs["last_seq"] == seqs[-1]
    assert all(e["message"] for e in logs["entries"])
    # 增量拉取：after_seq 只返回更晚的条目
    tail = c.get(f"/api/v1/scans/logs?after_seq={seqs[0]}", headers=headers).json()
    assert all(e["seq"] > seqs[0] for e in tail["entries"])

    # 列表接口按 account_id 过滤（顶部账号切换器的数据通路）
    aid_a, aid_b = (a["account_id"] for a in sorted(accounts, key=lambda x: x["account_id"]))
    for path in ("/api/v1/tasks", "/api/v1/resources"):
        per_a = c.get(f"{path}?limit=200&account_id={aid_a}", headers=headers).json()
        per_b = c.get(f"{path}?limit=200&account_id={aid_b}", headers=headers).json()
        both = c.get(f"{path}?limit=200", headers=headers).json()
        assert per_a["total"] == 5
        assert per_b["total"] == 5
        assert both["total"] == per_a["total"] + per_b["total"]
        assert {i["id"] for i in per_a["items"]}.isdisjoint({i["id"] for i in per_b["items"]})


def test_account_scan_only_single_account(client):
    """account_id 定向扫描：只为该账号生成运行与任务。"""
    c, container = client
    headers = login(c)
    account_b = _auth_account(c, headers, "b@example.com")

    r = c.post("/api/v1/scans", json={"account_id": account_b}, headers=headers)
    assert r.status_code == 202
    runs = r.json()["scan_runs"]
    # 备份范围：scan_runs 键为 "<account_id>:<library_external_id>"（默认范围仅个人图库）
    assert list(runs.keys()) == [f"{account_b}:primary-library"]

    # 定向同步：仅为该账号生成计划并入队
    r = c.post("/api/v1/sync/start", json={"account_id": account_b}, headers=headers)
    assert r.status_code == 202
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        tasks = c.get("/api/v1/tasks?limit=200", headers=headers).json()
        if tasks["total"] > 0 and all(t["state"] == "VERIFIED" for t in tasks["items"]):
            break
        time.sleep(0.2)
    assert tasks["total"] == 5  # 仅第二账号的资源


def test_add_account_rejects_bad_domain(client):
    c, _container = client
    headers = login(c)
    r = c.post(
        "/api/v1/accounts",
        json={"username": "x@example.com", "password": "pw", "domain": "de"},
        headers=headers,
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "VALIDATION"
