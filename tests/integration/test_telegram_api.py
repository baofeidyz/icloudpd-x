"""Telegram 管理 API 契约测试（change: telegram-webui-channel）。

覆盖（tasks 3.x / 4.4 / 4.5）：
- 六端点鉴权：未认证 401（错误信封形状）、写请求缺失 CSRF 403（PUT 全站防护）
- PUT config：掩码值 422、空 token 422、保存 → store 加密落盘 + 热重启、掩码回传
- 测试消息：无 allowed chat 明确失败、指定非 allowed chat 400、发送成功
- pending chat：发现 → 列表 → allow（持久化）/ deny / 未知 404
- 旧文件迁移：无可迁移 409、迁移成功且来源变 store、文件删除
- token 泄漏扫描：全部响应体、caplog、hub（SSE 数据源）均无完整 token
- 未认证路径零网络请求（未配置 = 完全禁用原则在 API 层保持）
"""

from __future__ import annotations

import json
import logging
import time
from queue import Empty, Queue
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend.app.adapters.fake.adapter import FakeAdapter
from backend.app.api.app import create_app
from backend.app.secrets.store import SecretStore
from backend.app.service import ServiceContainer

TOKEN = "999999:AAABBBCCCDDD"
TOKEN_SECRET_PART = "AAABBBCCCDDD"


class ScriptedTransport:
    """API 测试用 fake transport：注入 TelegramChannel，记录发送、接收投递更新。"""

    instances: list[ScriptedTransport] = []

    def __init__(self, token: str) -> None:
        self.token = token
        self.sent: list[tuple[int, str]] = []
        self._q: Queue = Queue()
        self.calls = 0
        ScriptedTransport.instances.append(self)

    def push(self, updates: list[dict]) -> None:
        self._q.put(list(updates))

    def get_updates(self, offset: int, timeout: int) -> dict:
        self.calls += 1
        try:
            return {"result": self._q.get(timeout=min(timeout, 0.2))}
        except Empty:
            return {"result": []}

    def send_message(self, chat_id: int, text: str) -> bool:
        self.sent.append((chat_id, text))
        return True


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("ICLOUD_BACKUP_DB", str(tmp_path / "tg.db"))
    for var in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_IDS", "ICLOUDPD_MASTER_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("backend.app.channel.telegram.HttpTransport", ScriptedTransport)
    ScriptedTransport.instances = []
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'tg.db'}",
        adapter=FakeAdapter([], page_size=10),
        storage_root_path=str(tmp_path / "photos"),
    )
    container.bootstrap_account()
    app = create_app(container, config_dir=str(config_dir))
    client = TestClient(app)
    yield SimpleNamespace(
        client=client,
        container=container,
        config_dir=str(config_dir),
        tmp_path=tmp_path,
    )
    app.state.telegram.stop()


def login(env) -> dict:
    r = env.client.post("/api/v1/auth/setup", json={"password": "correct horse"})
    assert r.status_code == 200
    return {"X-CSRF-Token": r.json()["csrf_token"]}


def wait_until(fn, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if fn():
            return True
        time.sleep(0.02)
    return False


def assert_no_token_leak(env, text: str) -> None:
    assert TOKEN_SECRET_PART not in text


# ---------- 鉴权与 CSRF（3.1）----------

def test_all_endpoints_require_auth(env):
    paths = [
        ("get", "/api/v1/telegram/status", None),
        ("put", "/api/v1/telegram/config", {"token": TOKEN, "chat_ids": []}),
        ("post", "/api/v1/telegram/config/migrate", None),
        ("post", "/api/v1/telegram/test", {}),
        ("get", "/api/v1/telegram/pending_chats", None),
        ("post", "/api/v1/telegram/pending_chats/42", {"action": "allow"}),
    ]
    for method, path, body in paths:
        kwargs = {"json": body} if method != "get" else {}
        r = getattr(env.client, method)(path, **kwargs)
        assert r.status_code == 401, (method, path)
        assert set(r.json()["error"]) == {"code", "message", "request_id"}
    # 未认证路径零网络请求（渠道从未被装配）
    assert ScriptedTransport.instances == []


def test_put_config_missing_csrf_rejected(env):
    headers = login(env)
    _ = headers
    r = env.client.put("/api/v1/telegram/config", json={"token": TOKEN, "chat_ids": []})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "CSRF"
    assert ScriptedTransport.instances == []  # 被拒请求不触发任何渠道动作


def test_put_config_with_csrf_passes(env):
    login(env)
    r = env.client.put(
        "/api/v1/telegram/config",
        json={"token": TOKEN, "chat_ids": [42]},
        headers={"X-CSRF-Token": env.client.get("/api/v1/auth/csrf").json()["csrf_token"]},
    )
    assert r.status_code == 200
    assert r.json()["status"] == "saved"


# ---------- 状态与掩码回传（3.2 / D2）----------

def test_status_shape_and_mask(env):
    login(env)
    status = env.client.get("/api/v1/telegram/status").json()
    assert set(status) == {
        "configured", "token_masked", "config_source", "running",
        "allowed_chats", "last_poll_error", "last_inbound_at", "proxy_configured",
    }
    assert status["configured"] is False
    assert status["token_masked"] is None
    assert status["config_source"] == "none"
    assert status["running"] is False

    r = env.client.put(
        "/api/v1/telegram/config",
        json={"token": TOKEN, "chat_ids": [42]},
        headers={"X-CSRF-Token": env.client.get("/api/v1/auth/csrf").json()["csrf_token"]},
    )
    assert r.status_code == 200
    assert_no_token_leak(env, json.dumps(r.json()))
    status = env.client.get("/api/v1/telegram/status").json()
    assert status["configured"] is True
    assert status["token_masked"] == "****CDDD"
    assert status["config_source"] == "store"
    assert status["running"] is True
    assert status["allowed_chats"] == [42]
    assert_no_token_leak(env, json.dumps(status))


def test_put_config_encrypted_in_store(env):
    login(env)
    csrf = env.client.get("/api/v1/auth/csrf").json()["csrf_token"]
    env.client.put(
        "/api/v1/telegram/config",
        json={"token": TOKEN, "chat_ids": [42]},
        headers={"X-CSRF-Token": csrf},
    )
    # secrets.json 内容不含明文 token（AES-GCM 密文落盘）
    raw = (env.tmp_path / "config" / "secrets.json").read_text()
    assert_no_token_leak(env, raw)
    store = SecretStore(env.config_dir)
    assert store.get("telegram.token") == TOKEN


# ---------- 掩码值 / 空 token 校验（2.7 / D2）----------

def test_put_masked_token_rejected_422(env):
    login(env)
    csrf = env.client.get("/api/v1/auth/csrf").json()["csrf_token"]
    r = env.client.put(
        "/api/v1/telegram/config",
        json={"token": "****CDDD", "chat_ids": [42]},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "VALIDATION"
    status = env.client.get("/api/v1/telegram/status").json()
    assert status["configured"] is False  # 掩码值未写入 store
    assert not SecretStore(env.config_dir).has("telegram.token")


def test_put_empty_token_rejected_422(env):
    login(env)
    csrf = env.client.get("/api/v1/auth/csrf").json()["csrf_token"]
    r = env.client.put(
        "/api/v1/telegram/config",
        json={"token": "  ", "chat_ids": []},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 422


# ---------- token 可选（D2 修订版：已配置空/缺省 = 保持 token 仅更新 chat_ids）----------

def test_put_config_optional_token_keeps_existing(env):
    login(env)
    csrf = env.client.get("/api/v1/auth/csrf").json()["csrf_token"]
    headers = {"X-CSRF-Token": csrf}
    env.client.put(
        "/api/v1/telegram/config",
        json={"token": TOKEN, "chat_ids": [42]},
        headers=headers,
    )
    # 空 token：保持现有 token，仅更新 chat_ids
    r = env.client.put(
        "/api/v1/telegram/config",
        json={"token": "  ", "chat_ids": [42, 43]},
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["token_masked"] == "****CDDD"
    assert_no_token_leak(env, json.dumps(r.json()))
    assert SecretStore(env.config_dir).get("telegram.token") == TOKEN  # token 未变
    status = env.client.get("/api/v1/telegram/status").json()
    assert status["allowed_chats"] == [42, 43]  # chat_ids 已热生效
    assert status["running"] is True
    assert status["token_masked"] == "****CDDD"

    # 缺省 token 键（JSON.stringify 丢弃 undefined）同样成功
    r = env.client.put(
        "/api/v1/telegram/config",
        json={"chat_ids": [42]},
        headers=headers,
    )
    assert r.status_code == 200
    assert SecretStore(env.config_dir).get("telegram.token") == TOKEN
    assert env.client.get("/api/v1/telegram/status").json()["allowed_chats"] == [42]


def test_put_masked_token_rejected_even_when_configured(env):
    """掩码值形态校验与是否已配置解耦：已配置后提交 **** 开头值仍 422。"""
    login(env)
    csrf = env.client.get("/api/v1/auth/csrf").json()["csrf_token"]
    headers = {"X-CSRF-Token": csrf}
    env.client.put(
        "/api/v1/telegram/config",
        json={"token": TOKEN, "chat_ids": [42]},
        headers=headers,
    )
    r = env.client.put(
        "/api/v1/telegram/config",
        json={"token": "****CDDD", "chat_ids": [43]},
        headers=headers,
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "VALIDATION"
    # 原 token 与 chat_ids 均未被污染
    assert SecretStore(env.config_dir).get("telegram.token") == TOKEN
    assert env.client.get("/api/v1/telegram/status").json()["allowed_chats"] == [42]


def test_put_config_without_token_keeps_existing(env):
    """design D2 修订版：已配置时空/缺省 token = 保持现有 token，仅更新 chat_ids。"""
    login(env)
    csrf = env.client.get("/api/v1/auth/csrf").json()["csrf_token"]
    env.client.put(
        "/api/v1/telegram/config",
        json={"token": TOKEN, "chat_ids": [42]},
        headers={"X-CSRF-Token": csrf},
    )
    r = env.client.put(
        "/api/v1/telegram/config",
        json={"chat_ids": [42, 43]},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 200
    assert_no_token_leak(env, json.dumps(r.json()))
    status = env.client.get("/api/v1/telegram/status").json()
    assert status["token_masked"] == "****CDDD"  # token 未被掩码值污染
    assert status["configured"] is True
    assert status["allowed_chats"] == [42, 43]
    assert SecretStore(env.config_dir).get("telegram.token") == TOKEN


# ---------- 热重启（3.3）----------

def test_put_config_hot_restarts(env):
    login(env)
    csrf = env.client.get("/api/v1/auth/csrf").json()["csrf_token"]
    env.client.put(
        "/api/v1/telegram/config",
        json={"token": TOKEN, "chat_ids": [42]},
        headers={"X-CSRF-Token": csrf},
    )
    r = env.client.put(
        "/api/v1/telegram/config",
        json={"token": TOKEN, "chat_ids": [42, 43]},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 200
    status = env.client.get("/api/v1/telegram/status").json()
    assert status["allowed_chats"] == [42, 43]  # 热生效
    assert status["running"] is True


# ---------- 测试消息（3.4）----------

def test_test_message_without_allowed_chat_fails_clearly(env):
    login(env)
    csrf = env.client.get("/api/v1/auth/csrf").json()["csrf_token"]
    env.client.put(
        "/api/v1/telegram/config",
        json={"token": TOKEN, "chat_ids": []},
        headers={"X-CSRF-Token": csrf},
    )
    r = env.client.post("/api/v1/telegram/test", json={}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 409
    body = r.json()["error"]
    assert body["code"] == "NO_TARGET"
    assert_no_token_leak(env, json.dumps(body))


def test_test_message_success_and_not_allowed_chat(env):
    login(env)
    csrf = env.client.get("/api/v1/auth/csrf").json()["csrf_token"]
    env.client.put(
        "/api/v1/telegram/config",
        json={"token": TOKEN, "chat_ids": [42]},
        headers={"X-CSRF-Token": csrf},
    )
    r = env.client.post("/api/v1/telegram/test", json={}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200
    assert r.json() == {"status": "sent", "targets": [42], "failed": []}
    transport = ScriptedTransport.instances[-1]
    assert (42, transport.sent[-1][1]) == transport.sent[-1]

    r = env.client.post("/api/v1/telegram/test", json={"chat_id": 43}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "NOT_ALLOWED"


def test_test_message_when_not_configured(env):
    login(env)
    csrf = env.client.get("/api/v1/auth/csrf").json()["csrf_token"]
    r = env.client.post("/api/v1/telegram/test", json={}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "CHANNEL_NOT_RUNNING"


# ---------- pending chat（3.5）----------

def test_pending_discovery_allow_deny_flow(env):
    login(env)
    csrf = env.client.get("/api/v1/auth/csrf").json()["csrf_token"]
    env.client.put(
        "/api/v1/telegram/config",
        json={"token": TOKEN, "chat_ids": [42]},
        headers={"X-CSRF-Token": csrf},
    )
    transport = ScriptedTransport.instances[-1]
    transport.push(
        [
            {"update_id": 1, "message": {"chat": {"id": 777, "username": "@bob"}, "text": "hi"}},
        ]
    )
    assert wait_until(lambda: env.client.get("/api/v1/telegram/pending_chats").json())
    pending = env.client.get("/api/v1/telegram/pending_chats").json()
    assert pending == [
        {"chat_id": 777, "name": "@bob", "first_seen_at": pending[0]["first_seen_at"]}
    ]
    # 未授权消息不执行命令（无回复发送）
    assert all(cid != 777 for cid, _ in transport.sent)

    r = env.client.post(
        "/api/v1/telegram/pending_chats/777",
        json={"action": "allow"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 200
    assert env.client.get("/api/v1/telegram/pending_chats").json() == []
    status = env.client.get("/api/v1/telegram/status").json()
    assert status["allowed_chats"] == [42, 777]
    # allow 持久化进 store 的 chat_ids 条目
    assert SecretStore(env.config_dir).get("telegram.chat_ids") == "42,777"

    # deny：移出 pending 且不授权
    transport.push(
        [{"update_id": 2, "message": {"chat": {"id": 888, "first_name": "Eve"}, "text": "yo"}}]
    )
    assert wait_until(lambda: env.client.get("/api/v1/telegram/pending_chats").json())
    r = env.client.post(
        "/api/v1/telegram/pending_chats/888",
        json={"action": "deny"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 200
    assert 888 not in env.client.get("/api/v1/telegram/status").json()["allowed_chats"]

    # 未知 pending chat → 404；非法 action → 422
    assert (
        env.client.post(
            "/api/v1/telegram/pending_chats/31337", json={"action": "allow"}, headers={"X-CSRF-Token": csrf}
        ).status_code
        == 404
    )
    transport.push(
        [{"update_id": 3, "message": {"chat": {"id": 889, "first_name": "X"}, "text": "?"}}]
    )
    assert wait_until(lambda: env.client.get("/api/v1/telegram/pending_chats").json())
    assert (
        env.client.post(
            "/api/v1/telegram/pending_chats/889", json={"action": "hack"}, headers={"X-CSRF-Token": csrf}
        ).status_code
        == 422
    )


# ---------- 旧文件迁移（3.3 / D1）----------

def test_migrate_without_legacy_files_409(env):
    login(env)
    csrf = env.client.get("/api/v1/auth/csrf").json()["csrf_token"]
    r = env.client.post("/api/v1/telegram/config/migrate", headers={"X-CSRF-Token": csrf})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "NOTHING_TO_MIGRATE"


def test_migrate_legacy_files(env):
    login(env)
    csrf = env.client.get("/api/v1/auth/csrf").json()["csrf_token"]
    with open(f"{env.config_dir}/telegram.token", "w") as f:
        f.write("legacytoken12345\n")
    with open(f"{env.config_dir}/telegram.chat_ids", "w") as f:
        f.write("7,8\n")
    r = env.client.post("/api/v1/telegram/config/migrate", headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200
    assert r.json()["status"] == "migrated"
    assert_no_token_leak(env, json.dumps(r.json()))
    status = env.client.get("/api/v1/telegram/status").json()
    assert status["config_source"] == "store"
    assert status["configured"] is True
    assert status["token_masked"] == "****2345"
    import os

    assert not os.path.exists(f"{env.config_dir}/telegram.token")
    assert not os.path.exists(f"{env.config_dir}/telegram.chat_ids")


# ---------- 泄漏扫描：caplog + hub（SSE 数据源）（4.4）----------

def test_no_token_leak_in_logs_or_hub_events(env, caplog):
    login(env)
    csrf = env.client.get("/api/v1/auth/csrf").json()["csrf_token"]
    with caplog.at_level(logging.DEBUG):
        env.client.put(
            "/api/v1/telegram/config",
            json={"token": TOKEN, "chat_ids": [42]},
            headers={"X-CSRF-Token": csrf},
        )
        env.client.post("/api/v1/telegram/config/migrate")
        env.client.post("/api/v1/telegram/test", json={})
        env.client.get("/api/v1/telegram/pending_chats")
    assert_no_token_leak(env, caplog.text)


def test_hub_telegram_events_contain_no_token(env):
    login(env)
    hub = env.container.hub
    q = hub.subscribe()
    csrf = env.client.get("/api/v1/auth/csrf").json()["csrf_token"]
    env.client.put(
        "/api/v1/telegram/config",
        json={"token": TOKEN, "chat_ids": [42]},
        headers={"X-CSRF-Token": csrf},
    )
    transport = ScriptedTransport.instances[-1]
    transport.push([{"update_id": 1, "message": {"chat": {"id": 777, "first_name": "Bob"}, "text": "hi"}}])
    assert wait_until(lambda: env.client.get("/api/v1/telegram/pending_chats").json())
    env.client.post("/api/v1/telegram/pending_chats/777", json={"action": "allow"}, headers={"X-CSRF-Token": csrf})
    events = []
    while True:
        try:
            events.append(q.get(timeout=0.5))
        except Empty:
            break
    telegram_events = [e for e in events if e["type"] == "telegram"]
    # payload 形态与前端 TelegramView 契约一致（kind 字段）
    assert any(e["kind"] == "status_changed" for e in telegram_events)
    assert any(
        e["kind"] == "pending_chat" and e["chat"]["chat_id"] == 777 for e in telegram_events
    )
    assert any(e["kind"] == "pending_chat_removed" and e["chat_id"] == 777 for e in telegram_events)
    assert_no_token_leak(env, json.dumps(telegram_events))
