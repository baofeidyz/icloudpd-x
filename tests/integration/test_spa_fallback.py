"""SPA fallback 回归：history 路由刷新不 404；API 未知路径保持 JSON 404。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend.app.adapters.fake.adapter import FakeAdapter, FakeAssetSpec, FakeResourceSpec
from backend.app.api.app import create_app
from backend.app.service import ServiceContainer


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ICLOUD_BACKUP_DB", str(tmp_path / "spa.db"))
    photos = tmp_path / "photos"
    photos.mkdir()
    # 构造一个带 index.html 的临时前端目录
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html><body>spa</body></html>")
    monkeypatch.setattr(
        "backend.app.main.FRONTEND_DIST_CANDIDATES", [dist], raising=False
    )
    adapter = FakeAdapter(
        [FakeAssetSpec(asset_id="a1", resources=[FakeResourceSpec(key="r1", version="v1", size=10)])],
        page_size=10,
    )
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'spa.db'}",
        adapter=adapter,
        storage_root_path=str(photos),
    )
    container.bootstrap_account()
    app = create_app(container)
    from backend.app.main import mount_frontend

    mount_frontend(app)
    with TestClient(app) as c:
        yield c


def test_root_serves_index(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "spa" in r.text


def test_history_routes_fallback_to_index(client):
    """刷新 /login 等深链接不再 404（用户报告的 bug）。"""
    for path in ("/login", "/tasks", "/resources", "/icloud-auth"):
        r = client.get(path)
        assert r.status_code == 200, f"{path} -> {r.status_code}"
        assert "spa" in r.text


def test_unknown_api_path_still_json_404(client):
    """未知 API 路径 404 走统一错误信封（security-contract-fixes #8，替代 {"detail":...}）。"""
    r = client.get("/api/v1/nonexistent")
    assert r.status_code == 404
    err = r.json()["error"]
    assert err["code"] == "NOT_FOUND"
    assert err["request_id"]


def test_unknown_health_path_json_404(client):
    r = client.get("/health/unknown")
    assert r.status_code == 404
