"""API 级调度设置生效测试（change: security-contract-fixes #1）：

PATCH /api/v1/settings 写库成功 → create_app 装配的 scheduler 即时 apply_settings，
调度行为（确认扫描延迟）真实变化。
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
    assert sched.confirmation_delay_minutes == 15
    r = c.patch(
        "/api/v1/settings",
        json={
            "confirmation_scan_interval_minutes": 45,
        },
        headers=headers,
    )
    assert r.status_code == 200
    assert sched.confirmation_delay_minutes == 45


def test_settings_read_back_after_patch(sched_client):
    c, _container, _sched = sched_client
    headers = login(c)
    c.patch("/api/v1/settings", json={"confirmation_scan_interval_minutes": 90}, headers=headers)
    assert c.get("/api/v1/settings", headers=headers).json()["confirmation_scan_interval_minutes"] == 90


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


def test_scrub_background_and_status(sched_client):
    """校验后台执行：POST 立即返回，GET 轮询读到运行态与最终结果。"""
    import time

    c, _container, _sched = sched_client
    headers = login(c)
    r = c.post("/api/v1/verifications", headers=headers)
    assert r.status_code == 202
    assert r.json()["status"] in ("scheduled", "running")
    # 轮询至完成（空库批很快）
    deadline = time.monotonic() + 10
    status_json = None
    while time.monotonic() < deadline:
        status_json = c.get("/api/v1/verifications", headers=headers).json()
        if not status_json["running"] and status_json["report"] is not None:
            break
        time.sleep(0.1)
    assert status_json is not None
    assert status_json["running"] is False
    assert status_json["report"] is not None
    assert "checked" in status_json["report"] and "corrupt" in status_json["report"]
    # 已完成后再次触发：幂等成功
    r = c.post("/api/v1/verifications", headers=headers)
    assert r.status_code == 202
    assert r.json()["status"] in ("scheduled", "running")


def test_photo_size_persisted_and_validated(sched_client):
    """photo-size（按账号的照片版本）可写可读；非法值 400；original 恒纳管。"""
    c, container, _sched = sched_client
    headers = login(c)
    account_id = container.account_id
    r = c.put(
        "/api/v1/photo-size",
        json={"account_id": account_id, "sizes": ["adjusted"]},
        headers=headers,
    )
    assert r.status_code == 200
    # original 强制纳入：存储值即生效值
    assert r.json()["sizes"] == ["original", "adjusted"]
    r = c.get(f"/api/v1/photo-size?account_id={account_id}", headers=headers)
    assert r.json()["sizes"] == ["original", "adjusted"]
    # 非法值（未开放值 / 空数组 / 非数组）→ 400
    for bad in (["heic"], [], "original"):
        r = c.put(
            "/api/v1/photo-size",
            json={"account_id": account_id, "sizes": bad},
            headers=headers,
        )
        assert r.status_code == 400
    # 容器 provider 按账号现读 DB（返回 vendor 角色键展开集）
    assert container._photo_sizes_for(account_id) == {"original", "adjusted"}
    # 未配置账号回退默认（original/original_alt/adjusted/live_motion_original）
    assert container._photo_sizes_for(account_id + 100) == {
        "original",
        "original_alt",
        "adjusted",
        "live_motion_original",
    }
    # None = 全部账号并集（URL 刷新兜底；仅一个账号有配置 → 并集即其配置）
    assert container._photo_sizes_for(None) == {"original", "adjusted"}


def test_verification_exports_and_permissions(sched_client):
    from backend.app.downloads import reports
    from backend.app.persistence.models import VerificationFinding

    c, container, _ = sched_client
    base = "/api/v1/verifications"
    assert c.get(base + "/history").status_code == 401
    headers = login(c)
    assert c.post(base, json={"mode": "invalid"}, headers=headers).status_code == 400
    assert c.post(base, json={"mode": "full"}).status_code == 403
    data = reports.begin(container.session_factory, "manual", "full")
    run_id = data["run_id"]
    data.update(checked=1, total=1, issues=1)
    reports.save(
        container.session_factory,
        data,
        "SUCCEEDED",
        [
            VerificationFinding(
                run_id=run_id, account_id=1, kind="missing", relative_path=" =formula.jpg"
            )
        ],
    )
    assert c.get(base + "/history").json()[0]["run_id"] == run_id
    url = f"{base}/{run_id}"
    assert c.get(url).json()["state"] == "SUCCEEDED"
    assert c.get(url + "/findings?account_id=2").json() == []
    assert c.get(url + "/findings?kind=missing").json()[0]["path"] == " =formula.jpg"
    assert c.get(url + "/export").json()["report"]["issues"] == 1
    assert "' =formula.jpg" in c.get(url + "/export?format=csv").text
    assert c.get(base + "/999").status_code == 404


def test_edited_copies_follow_the_checkbox_unless_a_policy_is_named(sched_client):
    """The page has only the "adjusted" box. Ticked: every edition is its own file.
    Naming a policy explicitly is still accepted, but it needs the box ticked."""
    c, container, _sched = sched_client
    headers = login(c)
    account_id = container.account_id

    def put(sizes, **extra):
        return c.put(
            "/api/v1/photo-size",
            json={"account_id": account_id, "sizes": sizes, **extra},
            headers=headers,
        )

    assert put(["original"]).json()["edited_policy"] == "original"
    assert container.edited_policy(account_id) == "original"
    assert put(["original", "adjusted"]).json()["edited_policy"] == "keep"
    assert container.edited_policy(account_id) == "keep"
    assert put(["original", "adjusted"], edited_policy="update").json()["edited_policy"] == "update"
    # Nothing to update when edited copies are not backed up at all.
    assert put(["original"], edited_policy="update").json()["edited_policy"] == "original"
    assert put(["original", "adjusted"], edited_policy="replace").status_code == 400


def test_filtered_exports_keep_run_totals_and_limit_paths(sched_client):
    import csv
    import io

    from backend.app.downloads import reports
    from backend.app.persistence.models import VerificationFinding

    client, container, _ = sched_client
    factory = container.session_factory
    data = reports.begin(factory, "manual", "full")
    data.update(issues=3, checked=3, total=3)
    findings = [
        VerificationFinding(run_id=data["run_id"], account_id=account, kind=kind, relative_path=name)
        for account, kind, name in [
            (1, "missing", "=formula.jpg"),
            (1, "offline", "offline.jpg"),
            (2, "missing", "other.jpg"),
        ]
    ]
    reports.save(factory, data, "SUCCEEDED", findings)
    url = f"/api/v1/verifications/{data['run_id']}/export"
    assert client.get(url).status_code in (401, 403)
    login(client)
    assert len(client.get(url).json()["findings"]) == 3
    params = {"kind": "missing", "account_id": 1}
    result = client.get(url, params=params).json()
    assert result["report"]["issues"] == 3
    assert result["report"]["exported_findings"] == 1
    assert [f["path"] for f in result["findings"]] == ["=formula.jpg"]
    response = client.get(url, params=dict(params, format="csv"))
    rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert [r[3] for r in rows[4:]] == ["'=formula.jpg"]
    assert client.get(url, params={"kind": "=formula"}).status_code == 422


def test_retired_schedules_are_ignored(sched_client):
    from backend.app.persistence.models import Setting

    c, container, scheduler = sched_client
    headers = login(c)
    legacy = {"daily_scan_enabled": True, "scrub_interval_days": 1}
    with container.session_factory() as session, session.begin():
        for key, value in legacy.items():
            session.add(Setting(key=key, value=str(value).lower()))
    scheduler.start()
    try:
        assert {job.id for job in scheduler._scheduler.get_jobs()} == {
            "confirmation-watch", "history-prune",
        }
        assert "schedule" not in c.get("/api/v1/status").json()["activity"]
        settings = c.get("/api/v1/settings", headers=headers).json()
        for key, value in legacy.items():
            assert key not in settings
            assert c.patch("/api/v1/settings", json={key: value}, headers=headers).status_code == 400
    finally:
        scheduler.shutdown()
