"""Telegram 渠道生命周期/pending 发现/配置解析/事件发布单测（fake transport 注入，design D8）。

覆盖：
- 三层配置解析优先级（env > store > file > none）与旧文件迁移（删除失败仅警告）
- 显式生命周期：幂等 start、stop join 带超时、restart 热生效、ChannelManager.stop join
- pending chat 全链路：入列（不执行命令）→ allow（持久化）→ 后续可执行；上限 FIFO 淘汰、TTL
- telegram SSE 事件发布（pending 到达/移除、状态变化），payload 无 token
- token 泄漏扫描：网络异常场景日志只含异常类型名
"""

from __future__ import annotations

import logging
import time
from queue import Empty, Queue
from unittest.mock import MagicMock

import pytest
import requests

from backend.app.channel import ChannelManager, TelegramControl
from backend.app.channel.telegram import (
    PendingChatRegistry,
    TelegramChannel,
    migrate_legacy_config,
    resolve_telegram_config,
)
from backend.app.events import EventHub
from backend.app.secrets.store import SecretStore
from backend.app.service import SyncControl

TOKEN = "999999:AAABBBCCCDDD"  # 形如真实 bot token（泄漏扫描的目标串）
TOKEN_SUFFIX = "CDDD"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.setattr("backend.app.channel.telegram.HttpTransport", FakeTransport)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_IDS", raising=False)
    monkeypatch.delenv("ICLOUDPD_MASTER_KEY", raising=False)


class FakeTransport:
    """fake transport（design D8）：getUpdates 阻塞等待投递，模拟长轮询。"""

    def __init__(self, token: str, error: Exception | None = None) -> None:
        self.token = token
        self.error = error
        self.sent: list[tuple[int, str]] = []
        self._q: Queue = Queue()
        self.calls = 0

    def push(self, updates: list[dict]) -> None:
        """投递一批 updates：一次 push = 一次长轮询返回。"""
        self._q.put(list(updates))

    def get_updates(self, offset: int, timeout: int) -> dict:
        self.calls += 1
        if self.error is not None:
            raise self.error
        try:
            return {"result": self._q.get(timeout=min(timeout, 0.2))}
        except Empty:
            return {"result": []}

    def send_message(self, chat_id: int, text: str) -> bool:
        self.sent.append((chat_id, text))
        return True


def make_update(update_id: int, chat_id: int, text: str, first_name: str = "Alice") -> dict:
    return {
        "update_id": update_id,
        "message": {"chat": {"id": chat_id, "first_name": first_name}, "text": text},
    }


def make_container(hub: EventHub | None = None) -> MagicMock:
    c = MagicMock()
    c.hub = hub if hub is not None else EventHub()
    c.sync_control = SyncControl()
    c.start_scan.return_value = {"1:primary": 7}
    return c


def make_channel(container=None, chat_ids=(42,), transport=None, error=None) -> TelegramChannel:
    container = container if container is not None else make_container()
    transport = transport if transport is not None else FakeTransport(TOKEN, error=error)
    channel = TelegramChannel(
        container,
        TOKEN,
        list(chat_ids),
        poll_timeout=1,
        transport=transport,
        clock=lambda: 1_000_000.0,
    )
    return channel


def wait_until(fn, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if fn():
            return True
        time.sleep(0.01)
    return False


# ---------- 4.1 三层配置解析优先级 ----------

def test_resolve_env_beats_store_and_file(monkeypatch, tmp_path):
    store = SecretStore(tmp_path / "store")
    store.set("telegram.token", "storetoken")
    store.set("telegram.chat_ids", "5,6")
    (tmp_path / "telegram.token").write_text("filetoken\n")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "envtoken")
    monkeypatch.setenv("TELEGRAM_CHAT_IDS", "42")
    token, chats, source = resolve_telegram_config(str(tmp_path), store)
    assert (token, chats, source) == ("envtoken", [42], "env")


def test_resolve_store_beats_file(monkeypatch, tmp_path):
    store = SecretStore(tmp_path / "store")
    store.set("telegram.token", "storetoken")
    store.set("telegram.chat_ids", "5,6")
    (tmp_path / "telegram.token").write_text("filetoken\n")
    (tmp_path / "telegram.chat_ids").write_text("77\n")
    token, chats, source = resolve_telegram_config(str(tmp_path), store)
    assert (token, chats, source) == ("storetoken", [5, 6], "store")


def test_resolve_file_without_store(monkeypatch, tmp_path):
    (tmp_path / "telegram.token").write_text("filetoken\n")
    (tmp_path / "telegram.chat_ids").write_text("77\n")
    token, chats, source = resolve_telegram_config(str(tmp_path), None)
    assert (token, chats, source) == ("filetoken", [77], "file")


def test_resolve_none(monkeypatch, tmp_path):
    token, chats, source = resolve_telegram_config(str(tmp_path), None)
    assert token is None and chats == [] and source == "none"


def test_resolve_degrades_when_store_corrupt(monkeypatch, tmp_path):
    """store 密文损坏 → 该层缺失降级，落到 file 层，绝不抛异常。"""
    store = SecretStore(tmp_path / "store")
    store.set("telegram.token", "storetoken")
    store.set("telegram.chat_ids", "5")
    store._entries["telegram.token"]["c"] = "ff"  # 篡改密文
    (tmp_path / "telegram.token").write_text("filetoken\n")
    token, _chats, source = resolve_telegram_config(str(tmp_path), store)
    assert (token, source) == ("filetoken", "file")


# ---------- 1.3 旧文件迁移 ----------

def test_migrate_legacy_moves_files_into_store(tmp_path):
    files_dir = tmp_path / "files"
    files_dir.mkdir()
    (files_dir / "telegram.token").write_text("legacytoken\n")
    (files_dir / "telegram.chat_ids").write_text("7,8\n")
    store = SecretStore(tmp_path / "store")
    result = migrate_legacy_config(str(files_dir), store)
    assert result["migrated"] is True
    assert store.get("telegram.token") == "legacytoken"
    assert store.get("telegram.chat_ids") == "7,8"
    assert not (files_dir / "telegram.token").exists()
    assert not (files_dir / "telegram.chat_ids").exists()
    # 迁移后解析来源变为 store
    token, _chats, source = resolve_telegram_config(str(files_dir), store)
    assert (token, source) == ("legacytoken", "store")


def test_migrate_legacy_delete_failure_only_warns(tmp_path, caplog):
    """删除失败仅警告不阻断迁移（目录只读 → unlink 失败，密文已落库）。"""
    files_dir = tmp_path / "files"
    files_dir.mkdir()
    (files_dir / "telegram.token").write_text("legacytoken\n")
    files_dir.chmod(0o555)
    store = SecretStore(tmp_path / "store")
    try:
        with caplog.at_level(logging.WARNING):
            result = migrate_legacy_config(str(files_dir), store)
    finally:
        files_dir.chmod(0o755)
    assert result["migrated"] is True
    assert store.get("telegram.token") == "legacytoken"
    assert (files_dir / "telegram.token").exists()


def test_migrate_legacy_nothing_to_migrate(tmp_path):
    store = SecretStore(tmp_path / "store")
    result = migrate_legacy_config(str(tmp_path), store)
    assert result["migrated"] is False


# ---------- 4.2 生命周期 ----------

def test_start_is_idempotent():
    channel = make_channel()
    channel.start()
    thread = channel._thread
    channel.start()
    channel.start()
    assert channel._thread is thread
    assert channel.is_running()
    assert channel.stop()


def test_stop_joins_thread_with_timeout():
    channel = make_channel()
    channel.start()
    assert channel.is_running()
    started = time.monotonic()
    assert channel.stop(timeout=5) is True
    assert not channel.is_running()
    assert time.monotonic() - started < 5  # join 在超时内返回


def test_status_snapshot_shape():
    channel = make_channel()
    channel.start()
    try:
        snap = channel.status_snapshot()
        assert snap["running"] is True
        assert snap["allowed_chats"] == [42]
        assert snap["last_poll_error"] is None
        assert snap["last_inbound_at"] is None
    finally:
        channel.stop()


def test_poll_error_recorded_with_type_only(caplog):
    """网络异常 → last_poll_error 记类型名+时间；日志只含类型名，无 token。"""
    err = requests.ConnectionError(f"HTTPSConnectionPool(host='api.telegram.org', port=443): url: /bot{TOKEN}/getUpdates")
    transport = FakeTransport(TOKEN, error=err)
    channel = make_channel(transport=transport)
    with caplog.at_level(logging.WARNING, logger="backend.app.channel.telegram"):
        channel.start()
        assert wait_until(lambda: channel.last_poll_error is not None)
        channel.stop()
    assert channel.last_poll_error["type"] == "ConnectionError"
    assert TOKEN not in channel.last_poll_error["type"]
    assert TOKEN not in caplog.text
    assert TOKEN_SUFFIX not in caplog.text


def test_send_failure_logs_type_only(caplog):
    err = requests.HTTPError(f"401 Client Error: for url: /bot{TOKEN}/sendMessage")
    transport = FakeTransport(TOKEN)
    transport.send_message = lambda chat_id, text: (_ for _ in ()).throw(err)
    channel = make_channel(transport=transport)
    with caplog.at_level(logging.WARNING, logger="backend.app.channel.telegram"):
        assert channel.send_test_message(42, "hello") is False
    assert TOKEN not in caplog.text
    assert "HTTPError" in caplog.text


def test_control_restart_hot_effect(tmp_path):
    """restart 热生效：旧渠道停止、新 allowed_chats/token 生效。"""
    container = make_container()
    store = SecretStore(tmp_path / "store")
    control = TelegramControl(container, config_dir=str(tmp_path), store=store)
    old = control.restart("oldtoken123", [1], source="store")
    assert old.is_running()
    new = control.restart(TOKEN, [42, 43], source="store")
    assert not old.is_running()
    assert new.is_running()
    assert new.allowed == {42, 43}
    assert control._channel() is new
    control.stop()
    assert not new.is_running()


def test_channel_manager_stop_joins_poll_thread():
    """ChannelManager.stop → channel.stop（join 带超时）→ 轮询线程退出。"""
    container = make_container()
    manager = ChannelManager(container.hub)
    channel = make_channel(container)
    manager.register(channel)
    manager.start()
    assert channel.is_running()
    manager.stop()
    assert not channel.is_running()


# ---------- 4.3 pending chat 全链路 ----------

def test_pending_full_chain_allow_then_execute():
    """未授权消息入列（不执行命令）→ allow → 后续消息可执行。"""
    container = make_container()
    transport = FakeTransport(TOKEN)
    transport.push([make_update(1, 777, "/scan", first_name="Bob")])
    channel = make_channel(container, chat_ids=[42], transport=transport)
    channel.start()
    try:
        assert wait_until(lambda: channel.has_pending(777))
        # 未授权消息绝不执行命令
        container.start_scan.assert_not_called()
        snap = channel.pending_snapshot()
        assert snap == [{"chat_id": 777, "name": "Bob", "first_seen_at": "1970-01-12T13:46:40+00:00"}]

        channel.allow_chat(777)
        assert not channel.has_pending(777)
        # 后续授权消息可执行命令并回复
        transport.push([make_update(2, 777, "/scan")])
        assert wait_until(lambda: container.start_scan.call_count == 1)
        assert wait_until(lambda: any(cid == 777 for cid, _ in transport.sent))
    finally:
        channel.stop()


def test_pending_allow_persists_to_store(tmp_path):
    """allow 持久化进 store 的 chat_ids 条目（design D3）。"""
    store = SecretStore(tmp_path / "store")
    store.set("telegram.token", TOKEN)
    store.set("telegram.chat_ids", "42")
    control = TelegramControl(make_container(), config_dir=str(tmp_path), store=store)
    channel = control.restart(TOKEN, [42], source="store")
    channel._pending.record(777, "Bob")
    control.resolve_pending(777, "allow")
    assert store.get("telegram.chat_ids") == "42,777"
    assert 777 in channel.allowed
    assert not channel.has_pending(777)


def test_pending_deny_removes_without_authorize(tmp_path):
    store = SecretStore(tmp_path / "store")
    control = TelegramControl(make_container(), config_dir=str(tmp_path), store=store)
    channel = control.restart(TOKEN, [42], source="store")
    channel._pending.record(999, "Mallory")
    control.resolve_pending(999, "deny")
    assert 999 not in channel.allowed
    assert not channel.has_pending(999)


def test_pending_unknown_chat_404(tmp_path):
    from backend.app.channel.control import TelegramControlError

    control = TelegramControl(make_container(), config_dir=str(tmp_path), store=None)
    control.restart(TOKEN, [42], source="store")
    with pytest.raises(TelegramControlError) as exc_info:
        control.resolve_pending(31337, "allow")
    assert exc_info.value.status == 404


def test_pending_fifo_eviction_at_capacity():
    reg = PendingChatRegistry(max_entries=3, clock=lambda: 1000.0)
    for cid, name in [(1, "a"), (2, "b"), (3, "c"), (4, "d")]:
        reg.record(cid, name)
    snap = reg.snapshot()
    assert [e["chat_id"] for e in snap] == [2, 3, 4]  # 最旧的 1 被 FIFO 淘汰


def test_pending_ttl_expiry():
    clock = {"now": 1000.0}
    reg = PendingChatRegistry(ttl_seconds=100, clock=lambda: clock["now"])
    reg.record(5, "e")
    clock["now"] = 1000.0 + 50
    assert len(reg.snapshot()) == 1
    clock["now"] = 1000.0 + 150  # 超过 TTL 24h 语义（此处用短 TTL 验证机制）
    assert reg.snapshot() == []
    assert not reg.has(5)


def test_pending_dedup_keeps_first_seen():
    clock = {"now": 1000.0}
    reg = PendingChatRegistry(clock=lambda: clock["now"])
    reg.record(5, "e")
    clock["now"] = 1005.0
    reg.record(5, "e")
    assert reg.snapshot()[0]["first_seen_at"] == "1970-01-01T00:16:40+00:00"


# ---------- 2.8 SSE 事件发布（payload 无 token）----------

def test_pending_chat_event_published():
    hub = EventHub()
    q = hub.subscribe()
    transport = FakeTransport(TOKEN)
    transport.push([make_update(1, 777, "hi", first_name="Bob")])
    channel = make_channel(container=make_container(hub), chat_ids=[42], transport=transport)
    channel.start()
    try:
        event = q.get(timeout=3)
        assert event["type"] == "telegram"
        # payload 形态与前端 TelegramView 契约一致（kind 字段）
        assert event["kind"] == "pending_chat"
        assert event["chat"] == {
            "chat_id": 777,
            "name": "Bob",
            "first_seen_at": "1970-01-12T13:46:40+00:00",
        }
    finally:
        channel.stop()


def test_allow_deny_events_published():
    hub = EventHub()
    q = hub.subscribe()
    channel = make_channel(container=make_container(hub))
    channel._pending.record(777, "Bob")
    channel._pending.record(888, "Eve")
    channel.allow_chat(777)
    channel.deny_chat(888)
    e1 = q.get(timeout=1)
    e2 = q.get(timeout=1)
    assert e1["kind"] == "pending_chat_removed"
    assert e1["chat_id"] == 777
    assert e2["kind"] == "pending_chat_removed"
    assert e2["chat_id"] == 888


def test_restart_event_published_without_token():
    hub = EventHub()
    q = hub.subscribe()
    control = TelegramControl(make_container(hub), config_dir=None, store=None)
    control.restart(TOKEN, [42], source="store")
    event = q.get(timeout=1)
    assert event["type"] == "telegram"
    assert event["kind"] == "status_changed"  # 不带全量状态，客户端自行 GET 刷新
    import json

    assert TOKEN not in json.dumps(event)  # payload 无完整 token


# ---------- token 掩码 ----------

def test_mask_token():
    from backend.app.channel.telegram import mask_token

    assert mask_token(TOKEN) == "****CDDD"
    assert mask_token("ab") == "****"
    assert mask_token(None) is None
    assert mask_token("") is None


# ---------- 2.9 / 4.6 命令菜单注册 ----------

class MenuTransport(FakeTransport):
    """带 setMyCommands 记录的 fake transport。"""

    def __init__(self, token: str, ok: bool = True, boom: bool = False) -> None:
        super().__init__(token)
        self.menu_calls: list[list[dict]] = []
        self.menu_ok = ok
        self.menu_boom = boom

    def set_my_commands(self, commands: list[dict[str, str]]) -> bool:
        self.menu_calls.append(commands)
        if self.menu_boom:
            raise requests.ConnectionError(f"boom /bot{TOKEN}/setMyCommands")
        return self.menu_ok


def _wait_menu_calls(transport: MenuTransport, n: int = 1, timeout: float = 5.0) -> None:
    """轮询等待后台轮询线程完成菜单注册。

    start() 只拉起线程不等待（注册在 _poll_loop 首步执行，生产上刻意不阻塞
    start），断言前必须等待，否则 CI 高负载下线程未跑即断言为竞态失败。
    """
    deadline = time.monotonic() + timeout
    while len(transport.menu_calls) < n and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(transport.menu_calls) >= n, "setMyCommands 未在超时内被调用"


def test_set_my_commands_registered_on_start():
    from backend.app.channel.telegram import BOT_COMMANDS

    transport = MenuTransport(TOKEN)
    channel = make_channel(transport=transport)
    channel.start()
    try:
        _wait_menu_calls(transport)
        assert transport.menu_calls == [BOT_COMMANDS]
        commands = {c["command"] for c in transport.menu_calls[0]}
        assert commands == {
            "status", "accounts", "tasks", "scan", "pause", "resume",
            "retry_failed", "verify", "scrub", "settings", "help",
        }
        assert not any("login" in c or "auth" in c or "password" in c for c in commands)
    finally:
        channel.stop()


def test_command_menu_follows_ui_language(monkeypatch):
    """命令菜单说明跟随 WebUI 语种（ui_language=en → 英文描述）；语种变更可热刷新。"""
    from backend.app.channel import telegram as tg

    monkeypatch.setattr(tg, "resolve_ui_language", lambda c: "en")
    transport = MenuTransport(TOKEN)
    channel = make_channel(transport=transport)
    channel.start()
    try:
        _wait_menu_calls(transport)
        descs = {c["command"]: c["description"] for c in transport.menu_calls[0]}
        assert descs["status"] == "Backup status & completeness"
        assert descs["help"] == "Help (login is WebUI-only)"
        # 语种切回中文 → 重注册为中文菜单（refresh_commands 走同一入口）
        monkeypatch.setattr(tg, "resolve_ui_language", lambda c: "zh-Hans")
        channel.register_commands()
        assert transport.menu_calls[-1] == tg.BOT_COMMANDS
    finally:
        channel.stop()


def test_set_my_commands_failure_does_not_block_start(caplog):
    for transport in (MenuTransport(TOKEN, ok=False), MenuTransport(TOKEN, boom=True)):
        channel = make_channel(transport=transport)
        with caplog.at_level(logging.WARNING, logger="backend.app.channel.telegram"):
            channel.start()
            try:
                assert channel.is_running()  # 失败仅警告，不阻断启动
            finally:
                channel.stop()
        assert TOKEN not in caplog.text


# ---------- 4.6 新命令响应 ----------

def _multi_account_container():
    c = make_container()
    runtime = MagicMock()
    runtime.display_name = "j***@icloud.com"
    runtime.library_runs = {"lib:primary": {"last_scan_run_id": 5, "confirmation_run_id": None}}
    c.account_order = [1]
    c.account_runtimes = {1: runtime}
    c.evaluator.evaluate.return_value.summary.return_value = {
        "state_label": "下载中",
        "complete": False,
        "asset_rate": 0.5,
        "resource_rate": 0.25,
        "asset_complete": 1,
        "resource_complete": 1,
        "asset_denominator": 2,
        "resource_denominator": 4,
        "denominators": {"assets": 2, "resources": 4},
        "factors": {"validation_passed": True, "waiting_auth": False, "coverage_ok": True},
    }
    c.evaluator.evaluate.return_value.min_verify_level = "RESOURCE_VERIFIED"
    c.trigger_scrub.return_value = {"checked": 10, "corrupt": 1, "missing": 2, "repair_tasks": 3}
    return c


def test_accounts_command_lists_per_account():
    bot = make_channel(container=_multi_account_container())
    reply = bot.handle_command("/accounts", "42")
    assert reply is not None
    assert "j***@icloud.com" in reply
    assert "下载中" in reply
    assert "50.0%" in reply


def test_accounts_command_single_account_hint():
    bot = make_channel()  # MagicMock 容器无 account_order → 诚实提示
    reply = bot.handle_command("/accounts", "42")
    assert reply is not None and "/status" in reply


def test_verify_command_shows_factors_and_level():
    bot = make_channel(container=_multi_account_container())
    reply = bot.handle_command("/verify", "42")
    assert "校验判定：通过" in reply
    assert "等待认证：否" in reply
    assert "RESOURCE_VERIFIED" in reply


def test_scrub_command_replies_receipt():
    container = _multi_account_container()
    bot = make_channel(container=container)
    container.trigger_scrub_background.return_value = {"status":"scheduled","run_id":12}
    reply = bot.handle_command("/scrub", "42")
    container.trigger_scrub_background.assert_called_once_with(source="telegram")
    assert reply is not None and "#12" in reply and "scheduled" in reply


class _Row:
    def __init__(self, key: str, value: str) -> None:
        self.key = key
        self.value = value


class FakeSession:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def scalars(self, _select):
        return self

    def all(self):
        return self._rows


def test_settings_command_lists_whitelisted_keys():
    container = make_container()
    container.session_factory = lambda: FakeSession(
        [_Row("download_workers", "3"), _Row("min_verify_level", '"RESOURCE_VERIFIED"')]
    )
    bot = make_channel(container=container)
    reply = bot.handle_command("/settings", "42")
    assert "下载并发：3" in reply
    assert "最低校验等级：RESOURCE_VERIFIED" in reply


def test_settings_command_empty_shows_defaults_hint():
    container = make_container()
    container.session_factory = lambda: FakeSession([])
    bot = make_channel(container=container)
    reply = bot.handle_command("/settings", "42")
    assert reply is not None and "默认值" in reply


# ---------- 2.11 /status 多账号概要 ----------

def test_status_shows_aggregate_and_per_account_lines():
    bot = make_channel(container=_multi_account_container())
    reply = bot.handle_command("/status", "42")
    assert "结论：下载中" in reply
    assert "· j***@icloud.com：下载中" in reply


def test_status_legacy_single_run_path_unchanged():
    """旧路径（无多账号装配信息）保持既有输出。"""
    from backend.app.service import SyncControl

    container = make_container()
    container.last_scan_run_id = 1
    container.confirmation_run_id = None
    container.evaluator.evaluate.return_value.summary.return_value = {
        "state_label": "下载中",
        "complete": False,
        "asset_rate": 0.618,
        "resource_rate": 0.582,
        "denominators": {"assets": 89, "resources": 103},
    }
    container.sync_control = SyncControl()
    bot = make_channel(container=container)
    reply = bot.handle_command("/status", "42")
    assert "下载中" in reply and "61.8%" in reply


# ---------- 2.12 / 4.7 凭证零经手 ----------

def test_credential_like_message_guided_not_logged(caplog):
    bot = make_channel()
    with caplog.at_level(logging.DEBUG):
        reply = bot.handle_command("123456:AAABBCCDDEEFFGGHHIIJJKK", "42")
    assert reply is not None and "WebUI" in reply
    assert "AAABBCCDDEEFFGGHHIIJJKK" not in reply  # 不回显
    assert "AAABBCCDDEEFFGGHHIIJJKK" not in caplog.text  # 不落原文


def test_apple_id_like_message_guided(caplog):
    bot = make_channel()
    with caplog.at_level(logging.DEBUG):
        reply = bot.handle_command("my.apple.id@icloud.com hunter2", "42")
    assert reply is not None and "WebUI" in reply
    assert "my.apple.id@icloud.com" not in reply
    assert "hunter2" not in reply
    assert "hunter2" not in caplog.text


def test_password_keyword_message_guided(caplog):
    """提及 password/密码 的非命令文本从宽触发引导（2.12）。"""
    bot = make_channel()
    with caplog.at_level(logging.DEBUG):
        reply = bot.handle_command("user password123\nadmin pass456", "42")
    assert reply is not None and "WebUI" in reply
    assert "password123" not in reply and "pass456" not in reply
    assert "password123" not in caplog.text


def test_fifo_eviction_publishes_pending_chat_removed():
    """FIFO 淘汰同样发布 pending_chat_removed（2.8：allow/deny/淘汰三类移除全覆盖）。"""
    hub = EventHub()
    q = hub.subscribe()
    channel = make_channel(container=make_container(hub))
    for cid in range(1, 22):  # 上限 20：录入第 21 条时 FIFO 淘汰 chat 1
        channel._pending.record(cid, f"name{cid}")
    event = q.get(timeout=1)
    assert event["type"] == "telegram"
    assert event["kind"] == "pending_chat_removed"
    assert event["chat_id"] == 1
    assert channel.has_pending(1) is False
    assert channel.has_pending(21) is True


def test_new_commands_ignored_for_unauthorized_chat():
    container = _multi_account_container()
    bot = make_channel(container=container, chat_ids=[42])
    for cmd in ("/accounts", "/verify", "/scrub", "/settings"):
        assert bot.handle_command(cmd, "999") is None, cmd
    container.trigger_scrub.assert_not_called()


def test_plain_non_command_text_keeps_help_hint():
    bot = make_channel()
    reply = bot.handle_command("你好", "42")
    assert reply is not None and "/help" in reply


def test_out_of_whitelist_command_no_state_change():
    container = make_container()
    bot = make_channel(container=container)
    reply = bot.handle_command("/nonsense", "42")
    assert reply is not None and "未知命令" in reply
    container.start_scan.assert_not_called()
    assert container.sync_control.is_paused() is False


# ---------- 轮询失败处理：原因分类 / 有界退避 / 自动恢复 / ok:false ----------


class ScriptedTransport(FakeTransport):
    """按脚本依次抛异常 / 返回数据，并记录每次 get_updates 调用时刻（验证退避节奏）。"""

    def __init__(self, token: str, script: list, error_after: Exception | None = None) -> None:
        super().__init__(token)
        self.script = list(script)
        self.error_after = error_after
        self.call_times: list[float] = []

    def get_updates(self, offset: int, timeout: int) -> dict:
        self.call_times.append(time.monotonic())
        self.calls += 1
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, Exception):
                raise step
            return step
        if self.error_after is not None:
            raise self.error_after
        return {"result": []}


def _make_retry_channel(transport, base: float = 0.02, cap: float = 0.08) -> TelegramChannel:
    return TelegramChannel(
        make_container(),
        TOKEN,
        [42],
        poll_timeout=1,
        transport=transport,
        clock=lambda: 1_000_000.0,
        retry_base=base,
        retry_max=cap,
    )


def test_classify_poll_error_orders_subclasses_before_parents():
    """原因码按 isinstance 顺序归类：ConnectTimeout 同时是 ConnectionError/Timeout，须先判。"""
    from backend.app.channel.telegram import TelegramApiError, classify_poll_error

    E = requests.exceptions
    assert classify_poll_error(TelegramApiError(401)) == "api"
    assert classify_poll_error(E.ProxyError("x")) == "proxy"
    assert classify_poll_error(E.ConnectTimeout("x")) == "connect_timeout"
    assert classify_poll_error(E.SSLError("x")) == "tls"
    assert classify_poll_error(E.ConnectionError("x")) == "connection"
    assert classify_poll_error(E.ReadTimeout("x")) == "timeout"
    # 畸形 / 协议不支持的代理地址：InvalidURL（含子类 InvalidProxyURL）与 InvalidSchema 不是
    # ConnectionError 子类，须单独归为 proxy_config（否则畸形代理显示成"未知错误"）
    assert classify_poll_error(E.InvalidURL("Proxy URL had unsupported scheme foo")) == "proxy_config"
    assert classify_poll_error(E.InvalidProxyURL("Please check proxy URL.")) == "proxy_config"
    assert classify_poll_error(E.InvalidSchema("Missing dependencies for SOCKS support.")) == "proxy_config"
    assert classify_poll_error(E.HTTPError("x")) == "http"
    assert classify_poll_error(E.JSONDecodeError("x", "{}", 0)) == "bad_response"
    assert classify_poll_error(RuntimeError("x")) == "unknown"


def test_poll_error_snapshot_exposes_readable_kind_not_message():
    """快照含稳定原因码 kind（供前端本地化）；异常消息体（含 /bot<token>/ 路径）绝不进入。"""
    import json

    err = requests.exceptions.ConnectTimeout(
        f"HTTPSConnectionPool(host='api.telegram.org', port=443): url: /bot{TOKEN}/getUpdates"
    )
    channel = make_channel(transport=FakeTransport(TOKEN, error=err))
    channel.start()
    try:
        assert wait_until(lambda: channel.last_poll_error is not None)
    finally:
        channel.stop()  # 默认退避 10s：stop 经 _stop_event.wait 立即返回，不受退避影响
    rec = channel.status_snapshot()["last_poll_error"]
    assert rec["kind"] == "connect_timeout"
    assert rec["type"] == "ConnectTimeout"  # 类名仍保留作技术细节（title 提示），不再是主文案
    assert rec["failures"] >= 1
    assert 10 <= rec["retry_in"] <= 60  # 默认退避表 10s→60s
    dumped = json.dumps(rec)
    assert TOKEN not in dumped and "api.telegram.org" not in dumped
    assert channel.status_snapshot()["proxy_configured"] is None  # fake transport 无探测 → 未知


def test_status_snapshot_reports_proxy_configured_from_transport():
    transport = FakeTransport(TOKEN)
    transport.proxy_configured = lambda: True
    assert make_channel(transport=transport).status_snapshot()["proxy_configured"] is True


def test_poll_loop_backs_off_and_recovers():
    """连续连接失败：退避 base→2×→4×（封顶），线程不退出；成功后计数复位、再失败回到 base。"""
    E = requests.exceptions
    transport = ScriptedTransport(
        TOKEN,
        script=[
            E.ConnectTimeout("t1"),
            E.ConnectTimeout("t2"),
            E.ConnectTimeout("t3"),
            {"result": []},  # 网络/代理恢复
            E.ConnectTimeout("t4"),
            {"result": []},
        ],
    )
    channel = _make_retry_channel(transport, base=0.05, cap=0.2)
    channel.start()
    try:
        assert wait_until(lambda: len(transport.call_times) >= 6, timeout=8.0)
        assert channel.is_running()
        assert channel.last_poll_error is None  # 最终成功 → 错误清空
    finally:
        channel.stop()
    t = transport.call_times
    d1, d2, d3, d5 = t[1] - t[0], t[2] - t[1], t[3] - t[2], t[5] - t[4]
    assert d1 >= 0.045 and d2 >= 0.095 and d3 >= 0.195  # 10→20→40 的指数节奏（这里 0.05/0.1/0.2）
    assert d3 < 0.6  # 封顶在 cap：第 3 次本应 4×base=0.2，即 cap，不再翻倍
    assert d5 < 0.19  # 成功后计数复位：再次失败回到 base（未复位则会等 cap=0.2）


def test_poll_failure_counter_caps_and_log_level_drops(caplog):
    """重复失败：failures 累加、retry_in 封顶；日志首次 WARNING、其后降 INFO（不刷屏）、无 token。"""
    transport = ScriptedTransport(TOKEN, script=[], error_after=requests.exceptions.ConnectTimeout("x"))
    channel = _make_retry_channel(transport, base=0.01, cap=0.02)
    with caplog.at_level(logging.INFO, logger="backend.app.channel.telegram"):
        channel.start()
        try:
            assert wait_until(
                lambda: channel.last_poll_error is not None and channel.last_poll_error["failures"] >= 3
            )
            rec = dict(channel.last_poll_error)
        finally:
            channel.stop()
    assert rec["kind"] == "connect_timeout"
    assert rec["retry_in"] == pytest.approx(0.02)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1  # 同一原因只告警一次
    assert sum(1 for r in caplog.records if "consecutive failures" in r.getMessage()) >= 3
    assert TOKEN not in caplog.text


def test_stop_is_responsive_during_backoff():
    """退避等待经 _stop_event.wait：默认 10s→60s 的长退避期间 stop 仍即时返回。"""
    transport = ScriptedTransport(TOKEN, script=[], error_after=requests.exceptions.ConnectTimeout("x"))
    channel = make_channel(transport=transport)
    channel.start()
    assert wait_until(lambda: channel.last_poll_error is not None)
    started = time.monotonic()
    assert channel.stop(timeout=3) is True
    assert time.monotonic() - started < 3


def test_command_menu_registered_after_network_recovers():
    """启动时断网 → setMyCommands 失败；轮询首次成功后自动补注册，成功后不再重复。"""
    import time as _time

    class FlakyMenuTransport(MenuTransport):
        def __init__(self) -> None:
            super().__init__(TOKEN)
            self.online = False

        def set_my_commands(self, commands: list[dict[str, str]]) -> bool:
            super().set_my_commands(commands)
            if not self.online:
                raise requests.exceptions.ConnectTimeout("offline")
            return True

    transport = FlakyMenuTransport()
    channel = make_channel(transport=transport)
    channel.start()
    try:
        assert wait_until(lambda: transport.menu_calls)  # 启动时已尝试（当时离线 → 失败）
        transport.online = True
        assert wait_until(lambda: len(transport.menu_calls) >= 2)  # 轮询成功后补注册
        n = len(transport.menu_calls)
        _time.sleep(0.3)
        assert len(transport.menu_calls) == n  # 注册成功后不再重复
    finally:
        channel.stop()


def test_telegram_ok_false_is_poll_error_not_silent_success():
    """getUpdates 返回 ok:false（如 401 token 失效）→ 记为 api 原因并退避重试，而非显示运行中。"""
    import json

    calls = {"n": 0}

    def get_updates(offset: int, timeout: int) -> dict:
        calls["n"] += 1
        return {"ok": False, "error_code": 401, "description": "Unauthorized"}

    transport = FakeTransport(TOKEN)
    transport.get_updates = get_updates
    channel = _make_retry_channel(transport, base=0.01, cap=0.02)
    channel.start()
    try:
        assert wait_until(lambda: channel.last_poll_error is not None and calls["n"] >= 3)
        rec = dict(channel.last_poll_error)
        assert channel.is_running()
    finally:
        channel.stop()
    assert (rec["kind"], rec["error_code"], rec["type"]) == ("api", 401, "TelegramApiError")
    assert "Unauthorized" not in json.dumps(rec)  # description 不进快照（D6 保守口径）


# ---------- 代理设置相关失败：畸形代理可读且不停止；代理凭证绝不落日志/快照 ----------

def test_malformed_proxy_url_is_readable_and_loop_keeps_retrying():
    """代理地址协议不支持（requests InvalidURL）→ 原因码 proxy_config，线程存活并继续退避重试。"""
    err = requests.exceptions.InvalidURL(
        "Proxy URL had unsupported scheme foo, should use http:// or https://"
    )
    transport = ScriptedTransport(TOKEN, script=[], error_after=err)
    channel = _make_retry_channel(transport, base=0.01, cap=0.02)
    channel.start()
    try:
        assert wait_until(
            lambda: channel.last_poll_error is not None and channel.last_poll_error["failures"] >= 3
        )
        rec = dict(channel.last_poll_error)
        assert channel.is_running()  # 既不崩溃也不永久停止
    finally:
        channel.stop()
    assert (rec["kind"], rec["type"]) == ("proxy_config", "InvalidURL")
    assert rec["retry_in"] == pytest.approx(0.02)


def test_proxy_credentials_and_token_never_logged_or_exposed(caplog):
    """requests 异常消息体可能同时含 /bot<token>/ 路径与代理凭证：日志与快照都只含类名/原因码。"""
    import json

    secret = "S3cretPass"
    err = requests.exceptions.ProxyError(
        f"HTTPSConnectionPool(host='api.telegram.org', port=443): Max retries exceeded with url: "
        f"/bot{TOKEN}/getUpdates (Caused by ProxyError('Cannot connect to proxy.')); "
        f"proxy_url: http://alice:{secret}@10.0.0.1:8080"
    )
    transport = ScriptedTransport(TOKEN, script=[], error_after=err)
    channel = _make_retry_channel(transport, base=0.01, cap=0.02)
    with caplog.at_level(logging.DEBUG, logger="backend.app.channel.telegram"):
        channel.start()
        try:
            assert wait_until(
                lambda: channel.last_poll_error is not None and channel.last_poll_error["failures"] >= 2
            )
            snap = json.dumps(channel.status_snapshot())
        finally:
            channel.stop()
    assert channel.last_poll_error["kind"] == "proxy"
    for leaked in (secret, "alice", TOKEN, TOKEN_SUFFIX):
        assert leaked not in caplog.text
        assert leaked not in snap


def test_scrub_receipt_and_completion_share_run_and_ignore_replay(tmp_path, monkeypatch):
    import threading

    from backend.app.downloads import reports
    from backend.app.service import ServiceContainer

    container = ServiceContainer(db_url=f"sqlite+pysqlite:///{tmp_path/'events.db'}")
    events = container.hub.subscribe()
    transport = FakeTransport(TOKEN)
    channel = make_channel(container=container, transport=transport)
    release = threading.Event()
    original = reports.run

    def blocked(*args):
        assert release.wait(5)
        return original(*args)

    monkeypatch.setattr(reports, "run", blocked)
    try:
        receipt = channel.handle_command("/scrub", "42")
        assert "scheduled" in receipt and "完成" not in receipt
        duplicate = channel.handle_command("/scrub", "42")
        assert "running" in duplicate
        active = container.trigger_scrub()
        assert active["status"] == "running"
        run_id = active["run_id"]
        assert f"#{run_id}" in receipt and f"#{run_id}" in duplicate
    finally:
        release.set()
    event = events.get(timeout=5)
    assert event["type"] == "verify" and event["run_id"] == run_id
    channel.on_event(event)
    channel.on_event(event)
    assert len(transport.sent) == 1
    assert f"#{run_id} SUCCEEDED" in transport.sent[0][1]
    assert wait_until(lambda: not container.scrub_status()["running"])
    scheduled = container.trigger_scrub()
    status = container.scrub_status()
    assert status["manual"]["run_id"] == run_id
    assert status["scheduled"]["run_id"] == scheduled["run_id"] != run_id


@pytest.mark.parametrize("source", ["store", "env"])
def test_start_with_existing_token(tmp_path, monkeypatch, source):
    control = TelegramControl(make_container(), config_dir=str(tmp_path))
    store = SecretStore(tmp_path / "store")
    if source == "store":
        TelegramControl(make_container(), store=store).save_config(TOKEN, [42])
    else:
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    control.set_store(SecretStore(tmp_path / "store"))
    try:
        control.start()
        channel = control.manager.find("telegram")
        assert channel is not None and channel.is_running()
        control.start()
        assert control.manager.find("telegram") is channel
    finally:
        control.stop()
