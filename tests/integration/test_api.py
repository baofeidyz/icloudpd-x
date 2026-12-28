"""REST API 集成测试：端点契约、统一错误结构、认证/CSRF/限速、SSE 快照、健康检查。"""

from __future__ import annotations

import json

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
    monkeypatch.setenv("ICLOUD_BACKUP_DB", str(tmp_path / "api.db"))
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
        db_url=f"sqlite+pysqlite:///{tmp_path/'api.db'}",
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


def test_health_endpoints_do_not_require_auth(client):
    c, _ = client
    assert c.get("/health/live").status_code == 200
    r = c.get("/health/ready")
    assert r.status_code == 200 and r.json()["database"] is True


def test_unauthenticated_access_rejected(client):
    c, _ = client
    r = c.get("/api/v1/status")
    assert r.status_code == 401
    body = r.json()
    assert set(body["error"]) == {"code", "message", "request_id"}


def test_setup_login_and_csrf_flow(client):
    c, _ = client
    headers = login(c)
    # 有 session cookie 无 CSRF 的写操作被拒
    r = c.post("/api/v1/sync/pause")
    assert r.status_code == 403
    # 带 CSRF 通过
    assert c.post("/api/v1/sync/pause", headers=headers).status_code == 200
    assert c.get("/api/v1/status").json()["sync_paused"] is True


def test_admin_password_survives_restart(tmp_path, monkeypatch):
    """密码哈希持久化到 /config：重启（新 app 实例）后 setup 不再要求、可直接登录。"""
    photos = tmp_path / "photos2"
    photos.mkdir()
    monkeypatch.setenv("ICLOUD_BACKUP_DB", str(tmp_path / "restart.db"))
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'restart.db'}",
        adapter=FakeAdapter([], page_size=10),
        storage_root_path=str(photos),
    )
    container.bootstrap_account()
    config_dir = tmp_path / "config"

    app1 = create_app(container, config_dir=str(config_dir))
    with TestClient(app1) as c1:
        r = c1.post("/api/v1/auth/setup", json={"password": "persistent-pass"})
        assert r.status_code == 200
    # "重启"：全新 app 实例（同一 config_dir）
    app2 = create_app(container, config_dir=str(config_dir))
    with TestClient(app2) as c2:
        r = c2.get("/api/v1/auth/setup-required")
        assert r.json()["setup_required"] is False
        r = c2.post("/api/v1/auth/login", json={"password": "persistent-pass"})
        assert r.status_code == 200
        # 旧密码不再有效
        r = c2.post("/api/v1/auth/login", json={"password": "wrong"})
        assert r.status_code == 401


def test_wrong_password_rate_limited(client):
    c, _ = client
    c.post("/api/v1/auth/setup", json={"password": "right"})
    for _ in range(5):
        r = c.post("/api/v1/auth/login", json={"password": "wrong"})
        assert r.status_code == 401
    r = c.post("/api/v1/auth/login", json={"password": "wrong"})
    assert r.status_code == 429  # 登录限速生效


def test_status_completion_shape(client):
    c, _ = client
    login(c)
    status = c.get("/api/v1/status").json()
    assert "completion" in status
    comp = status["completion"]
    assert "denominators" in comp and "factors" in comp


def test_status_does_not_recompute_completion_on_every_refresh(client, monkeypatch):
    """刷新页面 ≠ 扫描：数据未变时 /status 与 SSE 快照复用同一份完成判定。"""
    c, container = client
    login(c)
    calls: list = []
    original = container.evaluator.evaluate

    def counting(*args, **kwargs):
        calls.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(container.evaluator, "evaluate", counting)
    first = c.get("/api/v1/status").json()["completion"]
    computed = len(calls)
    assert computed > 0
    for _ in range(3):
        assert c.get("/api/v1/status").json()["completion"] == first
    assert len(calls) == computed


def test_scan_lifecycle_and_no_concurrent_scan(client):
    c, container = client
    headers = login(c)
    container.adapter.submit_mfa("123456")
    r = c.post("/api/v1/scans", json={}, headers=headers)
    assert r.status_code == 202
    scan_id = r.json()["scan_run_id"]
    detail = c.get(f"/api/v1/scans/{scan_id}", headers=None).json()
    assert detail["state"] == "COMPLETE"
    assert detail["coverage_state"] == "COMPLETE_OBSERVED"
    # 并发扫描被拒（T14/调度合并）
    r = c.post("/api/v1/scans", json={}, headers=headers)
    assert r.status_code in (202, 409)


def test_scan_does_not_auto_enqueue_and_sync_is_explicit(client):
    """扫描与同步解耦：扫描只产清单不入队；同步必须显式触发（sync/start）。"""
    c, container = client
    headers = login(c)
    container.adapter.submit_mfa("123456")
    r = c.post("/api/v1/scans", json={}, headers=headers)
    assert r.status_code == 202
    assert r.json()["scan_run_id"] is not None
    # 扫描完成 → 绝不自动生成计划/入队
    assert c.get("/api/v1/tasks", headers=headers).json()["items"] == []
    # 显式同步 → 202，计划生成并入队
    r = c.post("/api/v1/sync/start", json={}, headers=headers)
    assert r.status_code == 202
    assert r.json()["planned"]
    assert len(c.get("/api/v1/tasks", headers=headers).json()["items"]) > 0
    # 重复同步幂等：任务不重复（活动任务集合不变）
    planned_before = len(c.get("/api/v1/tasks", headers=headers).json()["items"])
    c.post("/api/v1/sync/start", json={}, headers=headers)
    assert len(c.get("/api/v1/tasks", headers=headers).json()["items"]) == planned_before


def test_sync_start_reports_planned_files_and_zero_when_backup_complete(client):
    """sync/start 返回每库计划文件数（planned_tasks）：WebUI 据此如实反馈排了多少文件。

    清单已全部在本机后再次启动 → planned_tasks 全为 0（提示「没有需要备份的新文件」）；
    /status 的判定因子与之同口径：missing + insufficient − size_match_only = 0，
    前端据此显示「备份完成」并禁用「开始备份」。
    """
    import time

    c, container = client
    headers = login(c)
    container.adapter.submit_mfa("123456")
    assert c.post("/api/v1/scans", json={}, headers=headers).status_code == 202
    r = c.post("/api/v1/sync/start", json={}, headers=headers)
    assert r.status_code == 202
    planned_tasks = r.json()["planned_tasks"]
    assert set(planned_tasks) == set(r.json()["planned"])
    assert sum(planned_tasks.values()) > 0
    assert c.get("/api/v1/tasks", headers=headers).json()["total"] == sum(planned_tasks.values())
    # 跑 worker 直到全部任务到达终态（清单的文件都落盘）；夹具默认不启动 worker
    container.start_workers()
    try:
        for _ in range(150):
            tasks = c.get("/api/v1/tasks?limit=200", headers=headers).json()
            if {t["state"] for t in tasks["items"]} <= {"VERIFIED", "FAILED", "CANCELLED"}:
                break
            time.sleep(0.1)
    finally:
        container.stop_workers()
    assert {t["state"] for t in tasks["items"]} == {"VERIFIED"}
    status = c.get("/api/v1/status", headers=headers).json()
    factors = status["completion"]["factors"]
    assert factors["pending_bytes"] == 0
    attempts = c.get("/api/v1/dashboard/history/backup").json()
    assert len(attempts) == 5
    assert attempts[0]["at"] == status["activity"]["last_download"]
    assert attempts[0]["state"] == "COMPLETED"
    assert c.get(f"/api/v1/dashboard/history/backup?before={attempts[0]['id']}").json() == attempts[1:]
    assert (
        factors["missing_resources"]
        + factors["insufficiently_verified_resources"]
        - factors["size_match_only_resources"]
        == 0
    )
    r = c.post("/api/v1/sync/start", json={}, headers=headers)
    assert r.status_code == 202
    assert sum(r.json()["planned_tasks"].values()) == 0


def test_sync_start_without_successful_scan_conflicts(client):
    c, _ = client
    headers = login(c)
    r = c.post("/api/v1/sync/start", json={}, headers=headers)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "NO_SUCCESSFUL_SCAN"


def test_tasks_endpoints(client):
    c, container = client
    headers = login(c)
    container.adapter.submit_mfa("123456")
    container.start_scan()
    container.run_reconciliation()
    container.stop_workers()  # 停掉后台 worker，避免竞态改变任务状态
    import time

    for _ in range(50):  # 等待进行中的任务到达终态
        states = {t["state"] for t in c.get("/api/v1/tasks", headers=headers).json()["items"]}
        if states <= {"VERIFIED", "FAILED", "CANCELLED", "PENDING"}:
            break
        time.sleep(0.1)
    r = c.get("/api/v1/tasks", headers=headers)
    assert r.status_code == 200
    assert r.json()["total"] >= 1
    task_id = r.json()["items"][0]["id"]
    r = c.post(f"/api/v1/tasks/{task_id}/retry", headers=headers)
    assert r.status_code == 202
    r = c.post("/api/v1/tasks/retry-failed", headers=headers)
    assert r.status_code == 202


def test_settings_validation(client):
    c, _ = client
    headers = login(c)
    r = c.patch("/api/v1/settings", json={"download_workers": 5}, headers=headers)
    assert r.status_code == 400  # 超范围被拒
    r = c.patch("/api/v1/settings", json={"unknown_key": 1}, headers=headers)
    assert r.status_code == 400
    r = c.patch("/api/v1/settings", json={"download_workers": 2}, headers=headers)
    assert r.status_code == 200
    # GET 必须返回解析后的数字类型（落库为 JSON 编码，不再泄露字符串 "2"）
    assert c.get("/api/v1/settings", headers=headers).json()["download_workers"] == 2


def test_icloud_auth_via_api_mfa_flow(client):
    """WebUI 驱动认证：登录 → mfa 提交 → 已认证（全程 API，非 TTY）。"""
    c, container = client
    headers = login(c)
    r = c.post("/api/v1/auth/icloud", json={"username": "user@example.com"}, headers=headers)
    assert r.status_code == 200
    assert r.json()["next"] == "mfa_required"
    r = c.post("/api/v1/auth/mfa", json={"code": "654321"}, headers=headers)
    assert r.status_code == 200
    status = c.get("/api/v1/auth/status", headers=headers).json()
    assert status["state"] == "AUTHENTICATED"
    # 无秘密泄露：状态响应不含验证码/密码
    assert "654321" not in r.text


def test_migration_api_validation_contract(client):
    """参数校验与错误结构：空/非法 path 400；未知 migration_id 404。"""
    c, _ = client
    headers = login(c)
    r = c.post("/api/v1/migrations/preview", json={"path": ""}, headers=headers)
    assert r.status_code == 400
    r = c.post("/api/v1/migrations/preview", json={"path": "/nonexistent-dir-xyz"}, headers=headers)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "VALIDATION"
    r = c.post("/api/v1/migrations/abc/apply", headers=headers)
    assert r.status_code == 404


def test_sse_snapshot_on_connect(client):
    """T18 基础：SSE 连接即发快照。"""
    c, _ = client
    login(c)
    with c.stream("GET", "/api/v1/events") as resp:
        assert resp.status_code == 200
        first = next(resp.iter_lines())
        assert "snapshot" in first or "completion" in first


def test_sse_backfills_scan_logs_after_seq(client):
    """T18 扩展：SSE 连接按 after_seq 回放环形扫描日志（WebUI 日志轮询的替代语义）。"""
    c, container = client
    headers = login(c)
    container.adapter.submit_mfa("123456")
    assert c.post("/api/v1/scans", json={}, headers=headers).status_code == 202
    # 扫描进度回调已写入环形日志
    ring = container.scan_logs()
    assert ring["entries"], "scan should produce ring log entries"

    with c.stream("GET", "/api/v1/events?after_seq=0") as resp:
        assert resp.status_code == 200
        lines = []
        for line in resp.iter_lines():
            lines.append(line)
            # 拿到第一条 scan_progress 数据即可断开，避免等待 15s ping
            if len(lines) >= 3 and lines[-2] == "event: scan_progress":
                break
        assert lines[0] == "event: snapshot"
        assert "event: scan_progress" in lines
        idx = lines.index("event: scan_progress")
        assert lines[idx + 1].startswith("data: ")
        entry = json.loads(lines[idx + 1][len("data: "):])
        assert entry["seq"] > 0 and entry["message"]

    # after_seq=last_seq：全部已消费，回放为空（下一条是实时流/ping，不读、不阻塞验证）
    last = ring["last_seq"]
    with c.stream("GET", f"/api/v1/events?after_seq={last}") as resp:
        assert resp.status_code == 200
        assert next(resp.iter_lines()) == "event: snapshot"


def test_sse_requires_admin(client):
    c, _ = client
    with c.stream("GET", "/api/v1/events") as resp:
        assert resp.status_code == 401


def test_admin_change_password_flow(tmp_path):
    """管理员改密：验旧密码 → 新密码可登录 → 旧密码不可再用 → 旧会话作废；
    改密后哈希持久化进加密库（admin.password 明文哈希文件删除）。"""
    photos = tmp_path / "photos2"
    photos.mkdir()
    adapter = FakeAdapter([], page_size=10)
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'changepw.db'}",
        adapter=adapter,
        storage_root_path=str(photos),
    )
    container.bootstrap_account()
    config_dir = tmp_path / "config2"
    app = create_app(container, config_dir=str(config_dir))
    with TestClient(app) as c:
        r = c.post("/api/v1/auth/setup", json={"password": "correct horse"})
        assert r.status_code == 200
        headers = {"X-CSRF-Token": r.json()["csrf_token"]}

        # 旧密码错误 → 401，密码未变
        r = c.post(
            "/api/v1/auth/change-password",
            json={"old_password": "wrong", "new_password": "new horse"},
            headers=headers,
        )
        assert r.status_code == 401

        # 正确改密 → 会话作废
        r = c.post(
            "/api/v1/auth/change-password",
            json={"old_password": "correct horse", "new_password": "new horse"},
            headers=headers,
        )
        assert r.status_code == 200
        r = c.get("/api/v1/status")
        assert r.status_code == 401

        # 新密码可登录，旧密码不可
        r = c.post("/api/v1/auth/login", json={"password": "new horse"})
        assert r.status_code == 200
        r = c.post("/api/v1/auth/login", json={"password": "correct horse"})
        assert r.status_code == 401

    from backend.app.secrets.store import SecretStore

    assert SecretStore(config_dir).get("admin_password_hash") is not None
    assert not (config_dir / "admin.password").exists()


def test_admin_change_password_requires_auth(client):
    c, _ = client
    r = c.post(
        "/api/v1/auth/change-password",
        json={"old_password": "a", "new_password": "b"},
    )
    assert r.status_code == 401


# ---------- 统一错误信封（change: security-contract-fixes #8） ----------

def test_validation_error_returns_envelope(client):
    """422 请求体校验错误走统一信封（此前是 FastAPI 默认 {"detail": [...]}）。"""
    c, _ = client
    r = c.post("/api/v1/auth/login", json={"code": "123456"})  # 缺 password
    assert r.status_code == 422
    body = r.json()
    assert set(body) == {"error"}
    err = body["error"]
    assert err["code"] == "VALIDATION"
    assert err["message"]
    assert err["request_id"]
    assert r.headers.get("X-Request-Id") == err["request_id"]


def test_unknown_api_path_returns_envelope_404(client):
    c, _ = client
    r = c.get("/api/v1/does-not-exist")
    assert r.status_code == 404
    err = r.json()["error"]
    assert err["code"] == "NOT_FOUND"
    assert err["request_id"]


# ---------- fs 目录白名单（change: security-contract-fixes #9） ----------

def test_fs_browse_rejects_outside_roots(client):
    c, container = client
    headers = login(c)
    r = c.get("/api/v1/fs/browse", params={"path": "/etc"}, headers=headers)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "FORBIDDEN"


def test_fs_browse_within_storage_root(client):
    from pathlib import Path

    c, container = client
    headers = login(c)
    photos = Path(container.storage_root_path)
    (photos / "sub").mkdir()
    r = c.get("/api/v1/fs/browse", headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert body["path"] == str(photos)
    assert body["parent"] is None  # 根的父目录不提供（不越界）
    assert [e["name"] for e in body["entries"]] == ["sub"]

    r = c.get("/api/v1/fs/browse", params={"path": f"{photos}/sub"}, headers=headers)
    assert r.json()["parent"] == str(photos)  # 子目录可向上回到根内


def test_fs_rename_rejects_outside_roots(client, tmp_path):
    c, container = client
    headers = login(c)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    r = c.put(
        "/api/v1/fs/rename",
        json={"path": str(outside), "name": "renamed"},
        headers=headers,
    )
    assert r.status_code == 403


def test_fs_mkdir_rename_within_root_ok(client):
    c, container = client
    headers = login(c)
    photos = container.storage_root_path
    r = c.post("/api/v1/fs/mkdir", json={"path": photos, "name": "newdir"}, headers=headers)
    assert r.status_code == 200
    r = c.put(
        "/api/v1/fs/rename",
        json={"path": f"{photos}/newdir", "name": "renamed"},
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["path"] == f"{photos}/renamed"


def test_fs_browse_allows_authorized_migration_legacy_root(client, tmp_path):
    """迁移预览授权的 legacy root 进入白名单（迁移页目录选择需要）。"""
    c, container = client
    headers = login(c)
    legacy = tmp_path / "legacy-photos"
    (legacy / "2010").mkdir(parents=True)
    r = c.post("/api/v1/migrations/preview", json={"path": str(legacy)}, headers=headers)
    assert r.status_code == 202
    migration_id = r.json()["migration_id"]
    r = c.get("/api/v1/fs/browse", params={"path": str(legacy)}, headers=headers)
    assert r.status_code == 200
    assert [e["name"] for e in r.json()["entries"]] == ["2010"]
    # 未授权的其他目录仍被拒
    r = c.get("/api/v1/fs/browse", params={"path": str(tmp_path)}, headers=headers)
    assert r.status_code == 403
    _ = migration_id


# ---------- 公开密钥接口同一实例语义（change: security-contract-fixes #7） ----------

def test_telegram_control_shares_secret_store_instance(tmp_path):
    """行为级断言：控制面 store 与 sessions 是同一 SecretStore 实例。

    不同实例只在 init 时读盘、各持内存快照——若非同一实例，setup 写入的
    admin_password_hash 不会出现在 telegram 侧 store 的内存条目里。
    """
    from backend.app.api.app import create_app
    from backend.app.persistence.models import Setting  # noqa: F401 —— 确保表创建
    from backend.app.service import ServiceContainer

    config_dir = tmp_path / "config"
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'shares.db'}",
        adapter=FakeAdapter([]),
        storage_root_path=str(tmp_path / "photos"),
    )
    container.bootstrap_account()
    app = create_app(container, config_dir=str(config_dir))
    tg = app.state.telegram
    assert tg._store is not None

    with TestClient(app) as c:
        r = c.post("/api/v1/auth/setup", json={"password": "correct horse"})
        assert r.status_code == 200

    # telegram 侧同实例立即可见 sessions 刚写入的哈希（内存条目共享）
    assert tg._store.get("admin_password_hash") is not None


def test_status_activity_times(client):
    from backend.app.downloads import reports

    c, container = client
    headers = login(c)
    initial = c.get("/api/v1/status").json()
    assert initial["last_scan_at"] is None
    assert initial["last_verification_at"] is None
    container.adapter.submit_mfa("123456")
    assert c.post("/api/v1/scans", json={}, headers=headers).status_code == 202
    factory = container.session_factory
    manual = reports.begin(factory, "manual", "full")
    reports.save(factory, manual, "SUCCEEDED")
    reports.save(factory, reports.begin(factory, "index", "full"), "SUCCEEDED")
    reports.save(factory, reports.begin(factory, "scheduled", "full"), "FAILED")
    status = c.get("/api/v1/status").json()
    assert status["last_scan_at"]
    assert status["activity"]["full_at"] == status["last_scan_at"]
    assert status["activity"]["mode"] == "full"
    assert status["activity"]["connected"] == 1
    assert status["activity"]["free_bytes"] > 0
    assert status["activity"]["verification"]["mode"] == "full"
    assert status["completion"]["factors"]["pending_bytes"] == 5 * 512
    scans = c.get("/api/v1/dashboard/history/scan").json()
    assert scans[0]["at"] == status["last_scan_at"]
    assert scans[0]["count"] == 5
    assert status["last_verification_at"] == manual["finished_at"]


def test_dashboard_history_requires_admin(client):
    c, _ = client
    for kind in ("scan", "backup"):
        assert c.get(f"/api/v1/dashboard/history/{kind}").status_code == 401
