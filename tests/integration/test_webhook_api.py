"""Webhook 管理 API 契约测试（通知机制 / webhook / MT Photos 预设）。

覆盖：
- 九端点鉴权：未认证 401（错误信封形状）、写请求缺失 CSRF 403
- CRUD + 启停：保存 → 加密落盘 + 热生效（无需重启）、掩码/留空 = 沿用密钥
- 校验：scheme / userinfo / 未知阶段 / GET 带 body / 非法模板 / 越界超时 / 上限
- 测试发送：回显掩码后的「实际请求」+ 响应；未保存表单可测；有副作用语义
- MT Photos：预设展开为 GET /gallery/scan/{id} + x-api-key；列图库；Key 诊断
- 密钥泄漏扫描：全部响应体、caplog、hub（SSE 数据源）均无完整密钥
- 投递：sync 事件 → 命中阶段的端点收到；无关事件/已禁用端点不投递
"""

from __future__ import annotations

import json
import logging
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend.app.adapters.fake.adapter import FakeAdapter
from backend.app.api.app import create_app
from backend.app.channel.webhook import mtphotos as mtphotos_module
from backend.app.service import ServiceContainer

API_KEY = "sk_live_SECRETKEY9999"
BEARER = "Bearer topsecret-value"
URL_TOKEN = "abc123456789"
ALL_SECRETS = (API_KEY, BEARER, URL_TOKEN)


class RecordingSender:
    """替身投递器：记录每次「本应发出」的请求，返回可编排结果。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.next: dict = {"success": True, "status": 200, "duration_ms": 5,
                           "response": {"content_type": "application/json",
                                        "body": '{"scanResult":"ok","msg":"扫描任务已提交"}', "truncated": False},
                           "error": None}

    def __call__(self, endpoint, context, **kwargs):  # noqa: ANN001, ANN202
        self.calls.append({
            "id": endpoint["id"], "kind": endpoint["kind"], "method": endpoint["method"],
            "url": endpoint["url"], "headers": dict(endpoint.get("headers", {})),
            "body": endpoint.get("body", ""), "verified": context.get("verified"),
        })
        return dict(self.next)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("ICLOUD_BACKUP_DB", str(tmp_path / "wh.db"))
    for var in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_IDS", "ICLOUDPD_MASTER_KEY"):
        monkeypatch.delenv(var, raising=False)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'wh.db'}",
        adapter=FakeAdapter([], page_size=10),
        storage_root_path=str(tmp_path / "photos"),
    )
    container.bootstrap_account()
    app = create_app(container, config_dir=str(config_dir))
    # 测试替身替换真实 HTTP 投递：任何用例都不得打真实网络
    sender = RecordingSender()
    app.state.webhook.channel._sender = sender
    client = TestClient(app)
    yield SimpleNamespace(client=client, container=container, app=app, sender=sender,
                          config_dir=str(config_dir), tmp_path=tmp_path)
    app.state.webhook.stop()
    app.state.telegram.stop()


def login(env) -> str:  # noqa: ANN001
    r = env.client.post("/api/v1/auth/setup", json={"password": "correct horse"})
    assert r.status_code == 200
    return r.json()["csrf_token"]


def csrf(env) -> dict:  # noqa: ANN001
    return {"X-CSRF-Token": env.client.get("/api/v1/auth/csrf").json()["csrf_token"]}


def wait_until(fn, timeout: float = 3.0) -> bool:  # noqa: ANN001
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if fn():
            return True
        time.sleep(0.02)
    return False


def generic_payload(**overrides):  # noqa: ANN001
    return {
        "kind": "generic", "name": "nas-hook", "stages": ["backup_completed"],
        "url": f"https://nas.example/hook?token={URL_TOKEN}&v=1", "method": "POST",
        "headers": {"Authorization": BEARER, "Content-Type": "application/json"},
        "body": '{"ok": {{verified}}, "when": "{{time}}"}',
        **overrides,
    }


def mt_payload(**overrides):  # noqa: ANN001
    return {
        "kind": "mtphotos", "name": "家庭照片", "stages": ["backup_completed"],
        "mtphotos": {"base_url": "http://mt:8023", "api_key": API_KEY, "gallery_id": "7"},
        **overrides,
    }


def assert_no_secret_leak(env, text: str) -> None:  # noqa: ANN001
    for secret in ALL_SECRETS:
        assert secret not in text, f"secret leaked: {secret[:8]}…"


# ---------- 鉴权与 CSRF ----------

def test_all_endpoints_require_auth(env):
    paths = [
        ("get", "/api/v1/webhooks", None),
        ("get", "/api/v1/webhooks/meta", None),
        ("post", "/api/v1/webhooks", generic_payload()),
        ("put", "/api/v1/webhooks/abc", generic_payload()),
        ("delete", "/api/v1/webhooks/abc", None),
        ("patch", "/api/v1/webhooks/abc", {"enabled": False}),
        ("post", "/api/v1/webhooks/abc/test", None),
        ("post", "/api/v1/webhooks/test", generic_payload()),
        ("post", "/api/v1/webhooks/mtphotos/galleries", {"base_url": "http://mt", "api_key": "k"}),
    ]
    for method, path, body in paths:
        kwargs = {"json": body} if body is not None else {}
        r = getattr(env.client, method)(path, **kwargs)
        assert r.status_code == 401, (method, path)
        assert set(r.json()["error"]) == {"code", "message", "request_id"}
    assert env.sender.calls == []  # 未认证路径零投递


def test_write_without_csrf_rejected(env):
    login(env)
    r = env.client.post("/api/v1/webhooks", json=generic_payload())
    assert r.status_code == 403 and r.json()["error"]["code"] == "CSRF"
    r = env.client.post("/api/v1/webhooks/test", json=generic_payload())
    assert r.status_code == 403
    assert env.sender.calls == []  # 被拒请求不触发任何投递


# ---------- CRUD ----------

def test_create_masks_secrets_in_response_and_persists_encrypted(env, caplog):
    caplog.set_level(logging.DEBUG)
    login(env)
    r = env.client.post("/api/v1/webhooks", json=generic_payload(), headers=csrf(env))
    assert r.status_code == 200, r.text
    ep = r.json()
    assert ep["kind"] == "generic" and ep["stages"] == ["backup_completed"] and ep["enabled"] is True
    assert ep["headers"]["authorization"] == "****" + BEARER[-4:]
    assert ep["headers"]["content-type"] == "application/json"  # 非密钥头原样
    assert ep["url"] == "https://nas.example/hook?token=****&v=1"
    # 落盘为密文：secrets.json 里不含任何明文密钥
    on_disk = (env.tmp_path / "config" / "secrets.json").read_text()
    for secret in ALL_SECRETS:
        assert secret not in on_disk and secret not in r.text and secret not in caplog.text


def test_update_keeps_secret_when_masked_or_blank(env):
    login(env)
    ep = env.client.post("/api/v1/webhooks", json=generic_payload(), headers=csrf(env)).json()
    # 回传掩码值（WebUI 把 GET 到的表单原样提交的常见路径）
    body = {**generic_payload(), "id": ep["id"], "name": "改名", "headers": {"authorization": ep["headers"]["authorization"]},
            "url": ep["url"]}
    r = env.client.put(f"/api/v1/webhooks/{ep['id']}", json=body, headers=csrf(env))
    assert r.status_code == 200 and r.json()["name"] == "改名"
    assert r.json()["headers"]["authorization"] == "****" + BEARER[-4:]
    assert r.json()["url"] == "https://nas.example/hook?token=****&v=1"
    # 真正发给对端的仍是明文（测试发送的替身记录的是渲染后的真实请求）
    env.client.post(f"/api/v1/webhooks/{ep['id']}/test", headers=csrf(env))
    call = env.sender.calls[-1]
    assert call["url"] == f"https://nas.example/hook?token={URL_TOKEN}&v=1"
    assert call["headers"]["authorization"] == BEARER


def test_update_blank_secret_keeps_existing(env):
    login(env)
    ep = env.client.post("/api/v1/webhooks", json=generic_payload(), headers=csrf(env)).json()
    body = {**generic_payload(), "id": ep["id"], "headers": {"authorization": "", "content-type": "text/plain"}}
    r = env.client.put(f"/api/v1/webhooks/{ep['id']}", json=body, headers=csrf(env))
    assert r.status_code == 200 and r.json()["headers"]["authorization"] == "****" + BEARER[-4:]


def test_update_can_rotate_secret(env):
    login(env)
    ep = env.client.post("/api/v1/webhooks", json=generic_payload(), headers=csrf(env)).json()
    body = {**generic_payload(), "id": ep["id"], "headers": {"authorization": "Bearer brand-new-token-42"}}
    r = env.client.put(f"/api/v1/webhooks/{ep['id']}", json=body, headers=csrf(env))
    assert r.status_code == 200 and r.json()["headers"]["authorization"] == "****n-42"
    env.client.post(f"/api/v1/webhooks/{ep['id']}/test", headers=csrf(env))
    assert env.sender.calls[-1]["headers"]["authorization"] == "Bearer brand-new-token-42"


def test_update_unknown_id_404(env):
    login(env)
    r = env.client.put("/api/v1/webhooks/nope", json=generic_payload(), headers=csrf(env))
    assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND"


def test_toggle_and_delete_take_effect_immediately(env):
    login(env)
    ep = env.client.post("/api/v1/webhooks", json=generic_payload(), headers=csrf(env)).json()
    # 热生效：保存后立即投递（无需重启进程/渠道）
    hub = env.container.hub
    hub.publish("sync", {"state": "completed", "verified": 12, "failed": 0, "has_failures": False, "auth_required": 0})
    assert wait_until(lambda: len(env.sender.calls) == 1)
    # 禁用后不再投递
    r = env.client.patch(f"/api/v1/webhooks/{ep['id']}", json={"enabled": False}, headers=csrf(env))
    assert r.status_code == 200 and r.json()["enabled"] is False
    hub.publish("sync", {"state": "completed", "verified": 1, "failed": 0, "has_failures": False, "auth_required": 0})
    time.sleep(0.3)
    assert len(env.sender.calls) == 1
    # 再启用恢复投递
    env.client.patch(f"/api/v1/webhooks/{ep['id']}", json={"enabled": True}, headers=csrf(env))
    hub.publish("sync", {"state": "completed", "verified": 2, "failed": 0, "has_failures": False, "auth_required": 0})
    assert wait_until(lambda: len(env.sender.calls) == 2)
    # 删除
    r = env.client.delete(f"/api/v1/webhooks/{ep['id']}", headers=csrf(env))
    assert r.status_code == 200
    assert env.client.get("/api/v1/webhooks").json()["endpoints"] == []
    r = env.client.delete(f"/api/v1/webhooks/{ep['id']}", headers=csrf(env))
    assert r.status_code == 404


def test_patch_rejects_anything_but_enabled(env):
    login(env)
    ep = env.client.post("/api/v1/webhooks", json=generic_payload(), headers=csrf(env)).json()
    for body in ({"enabled": "yes"}, {"enabled": True, "name": "x"}, {}):
        r = env.client.patch(f"/api/v1/webhooks/{ep['id']}", json=body, headers=csrf(env))
        assert r.status_code == 422, body


def test_only_matching_stage_events_are_delivered(env):
    login(env)
    env.client.post("/api/v1/webhooks", json=generic_payload(), headers=csrf(env))
    hub = env.container.hub
    for etype, payload in [("scan", {"state": "COMPLETE"}), ("task", {"task_id": 1, "state": "VERIFIED"}),
                           ("plan", {"scan_run_id": 1}), ("auth", {"state": "AUTH_REQUIRED"}),
                           ("telegram", {"kind": "status_changed"}), ("webhook", {"kind": "status_changed"}),
                           ("sync", {"state": "failed"})]:
        hub.publish(etype, payload)
    time.sleep(0.3)
    assert env.sender.calls == []
    hub.publish("sync", {"state": "completed", "verified": 3, "failed": 0, "has_failures": False, "auth_required": 0})
    assert wait_until(lambda: len(env.sender.calls) == 1)


def test_create_with_id_rejected_and_limit_enforced(env):
    login(env)
    r = env.client.post("/api/v1/webhooks", json={**generic_payload(), "id": "x"}, headers=csrf(env))
    assert r.status_code == 422
    for i in range(20):
        r = env.client.post("/api/v1/webhooks", json=generic_payload(name=f"h{i}"), headers=csrf(env))
        assert r.status_code == 200, r.text
    r = env.client.post("/api/v1/webhooks", json=generic_payload(name="overflow"), headers=csrf(env))
    assert r.status_code == 409 and r.json()["error"]["code"] == "LIMIT"
    assert env.client.get("/api/v1/webhooks").json()["status"]["total"] == 20


# ---------- 校验 ----------

@pytest.mark.parametrize("overrides", [
    {"url": "file:///etc/passwd"},
    {"url": "gopher://x"},
    {"url": "http://user:pass@h.example/"},
    {"url": "http://"},
    {"stages": ["scan_done"]},
    {"stages": []},
    {"method": "GET", "body": "x=1"},
    {"method": "DELETE"},
    {"headers": {"Host": "evil"}},
    {"headers": {"Content-Length": "5"}},
    {"body": "{{oops"},
    {"headers": {"X-Thing": "{{a b}"}},
    {"timeout_seconds": 600},
    {"timeout_seconds": "10"},
    {"kind": "slack"},
    {"name": "   "},
])
def test_invalid_config_rejected_422(env, overrides):
    login(env)
    r = env.client.post("/api/v1/webhooks", json=generic_payload(**overrides), headers=csrf(env))
    assert r.status_code == 422, (overrides, r.text)
    assert r.json()["error"]["code"] == "VALIDATION"
    assert env.client.get("/api/v1/webhooks").json()["endpoints"] == []


def test_unsaved_form_can_be_tested_before_saving(env):
    login(env)
    r = env.client.post("/api/v1/webhooks/test", json=generic_payload(), headers=csrf(env))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["success"] is True and body["status"] == 200
    assert body["request"]["headers"]["authorization"] == "****" + BEARER[-4:]  # 回显掩码视图
    assert body["request"]["url"] == "https://nas.example/hook?token=****&v=1"
    assert json.loads(body["request"]["body"]) == {"ok": 12, "when": "2026-01-01T00:00:00+00:00"}
    assert body["response"]["body"] == '{"scanResult":"ok","msg":"扫描任务已提交"}'
    assert_no_secret_leak(env, r.text)
    assert env.client.get("/api/v1/webhooks").json()["endpoints"] == []  # 不落库


def test_saved_endpoint_test_echoes_masked_request_and_failure(env):
    login(env)
    ep = env.client.post("/api/v1/webhooks", json=generic_payload(), headers=csrf(env)).json()
    env.sender.next = {"success": False, "status": None, "duration_ms": 8001, "response": None,
                       "error": {"kind": "timeout", "detail": "ConnectTimeout"}}
    r = env.client.post(f"/api/v1/webhooks/{ep['id']}/test", headers=csrf(env))
    assert r.status_code == 200
    body = r.json()
    assert body["success"] is False and body["error"] == {"kind": "timeout", "detail": "ConnectTimeout"}
    assert body["duration_ms"] == 8001
    assert body["request"]["method"] == "POST"
    r = env.client.post("/api/v1/webhooks/nope/test", headers=csrf(env))
    assert r.status_code == 404


def test_crashing_endpoint_does_not_kill_delivery_thread(env, caplog):
    """某端点投递时抛异常：线程存活，其后排队的端点照常投递。"""
    caplog.set_level(logging.INFO)
    login(env)
    crashing = env.client.post("/api/v1/webhooks", json=generic_payload(name="crashes"), headers=csrf(env)).json()
    healthy = env.client.post("/api/v1/webhooks", json=mt_payload(name="healthy"), headers=csrf(env)).json()

    delivered: list[str] = []

    class CrashingOnOne(RecordingSender):
        def __call__(self, endpoint, context, **kw):  # noqa: ANN001, ANN202
            if endpoint["id"] == crashing["id"]:
                raise RuntimeError("simulated crash")
            delivered.append(endpoint["id"])
            return {"success": True, "status": 200, "duration_ms": 1, "response": None, "error": None}

    env.app.state.webhook.channel._sender = CrashingOnOne()
    sync = {"state": "completed", "verified": 1, "failed": 0, "has_failures": False, "auth_required": 0}
    env.container.hub.publish("sync", sync)
    # 两个端点命中同一阶段：crashing 排在前面（按 id 排序入队），healthy 在其后
    assert wait_until(lambda: delivered == [healthy["id"]]), delivered
    assert env.app.state.webhook.channel.is_running()
    # 崩溃后的下一条事件仍能投递到健康端点
    env.container.hub.publish("sync", sync)
    assert wait_until(lambda: delivered == [healthy["id"], healthy["id"]])
    assert_no_secret_leak(env, caplog.text)


def test_meta_lists_stage_and_variables(env):
    login(env)
    r = env.client.get("/api/v1/webhooks/meta")
    assert r.status_code == 200
    stages = r.json()["stages"]
    assert [s["id"] for s in stages] == ["backup_completed"]
    assert stages[0]["event_type"] == "sync"
    assert set(stages[0]["variables"]) >= {"verified", "failed", "has_failures", "auth_required", "time", "event"}


def test_status_endpoint_reports_counts(env):
    login(env)
    r = env.client.get("/api/v1/webhooks").json()
    assert r["endpoints"] == []
    assert r["status"] == {"running": True, "pending": 0, "total": 0, "enabled": 0, "store_available": True}
    env.client.post("/api/v1/webhooks", json=generic_payload(), headers=csrf(env))
    ep = env.client.post("/api/v1/webhooks", json=mt_payload(), headers=csrf(env)).json()
    assert env.client.get("/api/v1/webhooks").json()["status"] | {"total": 2, "enabled": 2} == \
        env.client.get("/api/v1/webhooks").json()["status"]
    env.client.patch(f"/api/v1/webhooks/{ep['id']}", json={"enabled": False}, headers=csrf(env))
    status = env.client.get("/api/v1/webhooks").json()["status"]
    assert (status["total"], status["enabled"], status["running"], status["store_available"]) == (2, 1, True, True)


# ---------- MT Photos 预设 ----------

def test_mtphotos_preset_expands_to_scan_request(env):
    login(env)
    r = env.client.post("/api/v1/webhooks", json=mt_payload(), headers=csrf(env))
    assert r.status_code == 200, r.text
    ep = r.json()
    assert ep["kind"] == "mtphotos" and ep["method"] == "GET" and ep["stages"] == ["backup_completed"]
    assert ep["url"] == "http://mt:8023/gallery/scan/7"
    assert ep["headers"] == {"x-api-key": "****" + API_KEY[-4:]}
    assert ep["mtphotos"] == {"base_url": "http://mt:8023", "gallery_id": "7", "scan_type": None}
    assert_no_secret_leak(env, r.text)
    # 真实投递形态（替身记录）：GET + 明文 key，无请求体
    r = env.client.post(f"/api/v1/webhooks/{ep['id']}/test", headers=csrf(env))
    assert r.status_code == 200 and r.json()["note"] == "ok · 扫描任务已提交"  # 识别 MT Photos 回应
    call = env.sender.calls[-1]
    assert (call["method"], call["url"], call["headers"]) == ("GET", "http://mt:8023/gallery/scan/7", {"x-api-key": API_KEY})
    assert call["body"] == ""
    assert_no_secret_leak(env, r.text)


def test_mtphotos_preset_base_url_trailing_slash_and_scan_type(env):
    login(env)
    payload = mt_payload(mtphotos={"base_url": "http://mt:8023/", "api_key": API_KEY, "gallery_id": "7",
                                   "scan_type": "incremental"})
    r = env.client.post("/api/v1/webhooks", json=payload, headers=csrf(env))
    assert r.status_code == 200
    assert r.json()["url"] == "http://mt:8023/gallery/scan/7?type=incremental"
    assert r.json()["mtphotos"]["scan_type"] == "incremental"


@pytest.mark.parametrize("mt", [
    {"base_url": "http://mt", "api_key": API_KEY, "gallery_id": "7/8"},
    {"base_url": "http://mt", "api_key": API_KEY, "gallery_id": "7?x=1"},
    {"base_url": "http://mt", "api_key": API_KEY, "gallery_id": ""},
    {"base_url": "http://mt", "api_key": "", "gallery_id": "7"},
    {"base_url": "http://mt", "api_key": API_KEY, "gallery_id": "7", "scan_type": "a;b"},
    {"base_url": "ftp://mt", "api_key": API_KEY, "gallery_id": "7"},
])
def test_mtphotos_preset_invalid_inputs_rejected(env, mt):
    login(env)
    r = env.client.post("/api/v1/webhooks", json=mt_payload(mtphotos=mt), headers=csrf(env))
    assert r.status_code == 422, (mt, r.text)


def test_mtphotos_update_keeps_key_when_masked(env):
    login(env)
    ep = env.client.post("/api/v1/webhooks", json=mt_payload(), headers=csrf(env)).json()
    # WebUI 原样回传掩码 Key，只改图库
    body = mt_payload(name="家庭照片", mtphotos={"base_url": "http://mt:8023", "api_key": ep["headers"]["x-api-key"],
                                                "gallery_id": "9"})
    r = env.client.put(f"/api/v1/webhooks/{ep['id']}", json={**body, "id": ep["id"]}, headers=csrf(env))
    assert r.status_code == 200, r.text
    assert r.json()["url"] == "http://mt:8023/gallery/scan/9"
    assert r.json()["headers"]["x-api-key"] == "****" + API_KEY[-4:]
    env.client.post(f"/api/v1/webhooks/{ep['id']}/test", headers=csrf(env))
    assert env.sender.calls[-1]["headers"]["x-api-key"] == API_KEY  # 明文沿用


class FakeResponse:
    def __init__(self, status_code: int, data=None, text: str = "") -> None:  # noqa: ANN001
        self.status_code = status_code
        self._data = data
        self.text = text or (json.dumps(data) if data is not None else "")
        self.headers = {"Content-Type": "application/json"}

    def json(self):  # noqa: ANN102
        if self._data is None:
            raise ValueError("no json")
        return self._data


def test_mtphotos_list_galleries_success(env, monkeypatch):
    login(env)
    seen: list[dict] = []

    def fake_get(url, headers=None, timeout=None, allow_redirects=True):  # noqa: ANN001
        seen.append({"url": url, "headers": dict(headers or {}), "redirect": allow_redirects})
        if url.endswith("/api-info"):
            return FakeResponse(200, {"version": "1.59.1", "build": "76F8E"})
        if url.endswith("/gallery"):
            return FakeResponse(200, [
                {"id": 7, "name": "家庭照片", "folders": [{"id": 1, "name": "photos", "path": "/photos/main"}]},
                {"id": 8, "name": "旅行", "folders": [{"id": 2, "name": "travel", "path": "/photos/travel"}]},
            ])
        return FakeResponse(404)

    monkeypatch.setattr(mtphotos_module.requests, "get", fake_get)
    r = env.client.post("/api/v1/webhooks/mtphotos/galleries",
                        json={"base_url": "http://mt:8023/", "api_key": API_KEY}, headers=csrf(env))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["server"] == {"reachable": True, "version": "1.59.1", "build": "76F8E"}
    assert body["galleries"] == [
        {"id": "7", "name": "家庭照片", "folders": ["/photos/main"]},
        {"id": "8", "name": "旅行", "folders": ["/photos/travel"]},
    ]
    assert all(h["redirect"] is False for h in seen)  # 不跟随重定向
    assert seen[0]["url"] == "http://mt:8023/api-info" and "x-api-key" not in seen[0]["headers"]  # 探测不带 key
    assert seen[1] == {"url": "http://mt:8023/gallery", "headers": {"x-api-key": API_KEY}, "redirect": False}
    assert_no_secret_leak(env, r.text)


@pytest.mark.parametrize("status,expected_code", [(401, "MTPHOTOS_UNAUTHORIZED"), (403, "MTPHOTOS_UNAUTHORIZED")])
def test_mtphotos_list_galleries_bad_key(env, monkeypatch, status, expected_code):
    login(env)
    monkeypatch.setattr(mtphotos_module.requests, "get",
                        lambda *a, **k: FakeResponse(200, {"version": "1.59.1"}) if a[0].endswith("/api-info")
                        else FakeResponse(status))
    r = env.client.post("/api/v1/webhooks/mtphotos/galleries",
                        json={"base_url": "http://mt", "api_key": API_KEY}, headers=csrf(env))
    assert r.status_code == 502 and r.json()["error"]["code"] == expected_code
    assert_no_secret_leak(env, r.text)


def test_mtphotos_list_galleries_unreachable_and_not_mtphotos(env, monkeypatch):
    login(env)
    import requests

    def boom(*a, **k):  # noqa: ANN002, ANN003
        raise requests.exceptions.ConnectionError(f"cannot connect to {API_KEY}")  # 异常文本里夹带密钥

    monkeypatch.setattr(mtphotos_module.requests, "get", boom)
    r = env.client.post("/api/v1/webhooks/mtphotos/galleries",
                        json={"base_url": "http://mt", "api_key": API_KEY}, headers=csrf(env))
    assert r.status_code == 502 and r.json()["error"]["code"] == "MTPHOTOS_UNREACHABLE"
    assert_no_secret_leak(env, r.text)  # 错误消息不含原始异常文本

    monkeypatch.setattr(mtphotos_module.requests, "get", lambda *a, **k: FakeResponse(404))
    r = env.client.post("/api/v1/webhooks/mtphotos/galleries",
                        json={"base_url": "http://other", "api_key": API_KEY}, headers=csrf(env))
    assert r.status_code == 502 and "not an MT Photos server" in r.json()["error"]["message"]

    r = env.client.post("/api/v1/webhooks/mtphotos/galleries", json={"api_key": API_KEY}, headers=csrf(env))
    assert r.status_code == 422


def test_mtphotos_list_galleries_uses_saved_key_when_blank(env, monkeypatch):
    login(env)
    ep = env.client.post("/api/v1/webhooks", json=mt_payload(), headers=csrf(env)).json()
    seen: list[str] = []

    def fake_get(url, headers=None, **k):  # noqa: ANN001, ANN003
        seen.append((headers or {}).get("x-api-key"))
        return FakeResponse(200, {"version": "1.59.1"}) if url.endswith("/api-info") else FakeResponse(200, [])

    monkeypatch.setattr(mtphotos_module.requests, "get", fake_get)
    # 已保存端点上「刷新图库列表」：留空 Key → 沿用已保存的
    r = env.client.post("/api/v1/webhooks/mtphotos/galleries",
                        json={"base_url": "http://mt:8023", "api_key": "", "id": ep["id"]}, headers=csrf(env))
    assert r.status_code == 200 and seen[-1] == API_KEY
    r = env.client.post("/api/v1/webhooks/mtphotos/galleries",
                        json={"base_url": "http://mt:8023", "api_key": "****9999", "id": ep["id"]}, headers=csrf(env))
    assert r.status_code == 200 and seen[-1] == API_KEY
    # 未知端点 + 空 Key：不得回退到别的端点的密钥（发出的是空 Key，由对端拒绝）
    r = env.client.post("/api/v1/webhooks/mtphotos/galleries",
                        json={"base_url": "http://mt:8023", "api_key": "", "id": "nope"}, headers=csrf(env))
    assert seen[-1] == "" and seen.count(API_KEY) == 2
    # 新建表单（无 id）+ 掩码 Key：没有可沿用的对象 → 同样不得借用任何已保存密钥
    r = env.client.post("/api/v1/webhooks/mtphotos/galleries",
                        json={"base_url": "http://mt:8023", "api_key": "****9999"}, headers=csrf(env))
    assert seen[-1] == "" and seen.count(API_KEY) == 2


def test_hub_events_carry_no_secret(env):
    """WebUI 刷新信号（SSE 数据源）只带 kind，不带配置。"""
    login(env)
    q = env.container.hub.subscribe()
    env.client.post("/api/v1/webhooks", json=generic_payload(), headers=csrf(env))
    events = []
    while True:
        try:
            events.append(q.get_nowait())
        except Exception:  # noqa: BLE001
            break
    hook_events = [e for e in events if e["type"] == "webhook"]
    assert hook_events and all(set(e) == {"type", "time", "kind"} for e in hook_events)
    assert_no_secret_leak(env, json.dumps(events, default=str))
