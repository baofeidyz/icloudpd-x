"""API 级调度设置生效测试（change: security-contract-fixes #1）：

PATCH /api/v1/settings 写库成功 → create_app 装配的 scheduler 即时 apply_settings，
调度行为（auto_scan / scrub 间隔 / 确认扫描延迟）真实变化。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend.app.adapters.fake.adapter import FakeAdapter
from backend.app.api.app import create_app
from backend.app.scheduler.scheduler import BackupScheduler
from backend.app.service import ServiceContainer


@pytest.fixture()
def sched_client(tmp_path, monkeypatch):
    monkeypatch.setenv("ICLOUD_BACKUP_DB", str(tmp_path / "sched.db"))
    photos = tmp_path / "photos"
    photos.mkdir()
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'sched.db'}",
        adapter=FakeAdapter([]),
        storage_root_path=str(photos),
    )
    container.bootstrap_account()
    scheduler = BackupScheduler(container)
    app = create_app(container, scheduler=scheduler)
    with TestClient(app) as c:
        yield c, container, scheduler


def login(c: TestClient) -> dict:
    r = c.post("/api/v1/auth/setup", json={"password": "correct horse"})
    assert r.status_code == 200
    return {"X-CSRF-Token": r.json()["csrf_token"]}


def test_settings_patch_applies_scheduler(sched_client):
    """PATCH settings 后 scheduler 属性即时变化（此前写设置全项目无人读取）。"""
    c, _container, sched = sched_client
    headers = login(c)
    assert sched.auto_scan is True
    assert sched.confirmation_delay_minutes == 15
    r = c.patch(
        "/api/v1/settings",
        json={
            "daily_scan_enabled": False,
            "scrub_interval_days": 7,
            "confirmation_scan_interval_minutes": 45,
        },
        headers=headers,
    )
    assert r.status_code == 200
    assert sched.auto_scan is False
    assert sched.scrub_interval_days == 7
    assert sched.confirmation_delay_minutes == 45


def test_settings_read_back_after_patch(sched_client):
    c, _container, _sched = sched_client
    headers = login(c)
    c.patch("/api/v1/settings", json={"scrub_interval_days": 90}, headers=headers)
    assert c.get("/api/v1/settings", headers=headers).json()["scrub_interval_days"] == 90


def test_ui_language_persisted_and_validated(sched_client):
    """ui_language（Telegram 菜单语种）可写可读；非法值 400。"""
    c, container, _sched = sched_client
    headers = login(c)
    r = c.patch("/api/v1/settings", json={"ui_language": "en"}, headers=headers)
    assert r.status_code == 200
    r = c.patch("/api/v1/settings", json={"ui_language": "fr"}, headers=headers)
    assert r.status_code == 400
    # 读回（GET 返回 JSON 解析后的字符串）
    assert c.get("/api/v1/settings", headers=headers).json()["ui_language"] == "en"
    # Telegram 菜单按该语言解析
    from backend.app.channel.telegram import resolve_ui_language

    assert resolve_ui_language(container) == "en"
