"""渠道包测试：Telegram 命令/授权/事件格式 + ChannelManager 扇出 + 多渠道扩展。"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from backend.app.channel import Channel, ChannelManager, build_channels
from backend.app.channel.base import InteractiveChannel
from backend.app.channel.telegram import TelegramChannel, resolve_telegram_config
from backend.app.events import EventHub
from backend.app.service import SyncControl


@pytest.fixture()
def container():
    c = MagicMock()
    c.sync_control = SyncControl()
    c.last_scan_run_id = 1
    c.confirmation_run_id = None
    c.evaluator.evaluate.return_value.summary.return_value = {
        "state_label": "下载中",
        "complete": False,
        "asset_rate": 0.618,
        "resource_rate": 0.582,
        "denominators": {"assets": 89, "resources": 103},
    }
    return c


@pytest.fixture()
def bot(container):
    b = TelegramChannel(container=container, token="TEST-TOKEN", allowed_chat_ids=[42])
    b._sent: list[tuple[int, str]] = []
    b._send = lambda chat, text: b._sent.append((chat, text))  # type: ignore[method-assign]
    return b


# ---------- Telegram 命令 ----------

def test_authorized_chat_gets_status(bot):
    reply = bot.handle_command("/status", "42")
    assert reply is not None
    assert "下载中" in reply
    assert "61.8%" in reply


def test_unauthorized_chat_silently_ignored(bot, container):
    assert bot.handle_command("/status", "999") is None
    assert bot.handle_command("/scan", "999") is None
    container.start_scan.assert_not_called()


def test_scan_command_calls_container(bot, container):
    # start_scan 现返回 {account:library: run_id}（多账号 dict 契约）
    container.start_scan.return_value = {"1:primary": 7}
    reply = bot.handle_command("/scan", "42")
    container.start_scan.assert_called_once()
    assert reply is not None and "7" in reply


def test_scan_command_reports_merge_when_locked(bot, container):
    container.start_scan.return_value = None
    reply = bot.handle_command("/scan", "42")
    assert reply is not None and "合并" in reply


def test_pause_resume_commands(bot):
    assert bot.container.sync_control.is_paused() is False
    bot.handle_command("/pause", "42")
    assert bot.container.sync_control.is_paused() is True
    bot.handle_command("/resume", "42")
    assert bot.container.sync_control.is_paused() is False


def test_retry_failed_command(bot, container):
    container.queue.retry_all_failed.return_value = 5
    reply = bot.handle_command("/retry_failed", "42")
    container.queue.retry_all_failed.assert_called_once()
    assert reply is not None and "5" in reply


def test_unknown_command_replies_help_hint(bot):
    reply = bot.handle_command("/nonsense", "42")
    assert reply is not None
    assert "未知命令" in reply and "/help" in reply


# ---------- 事件格式 ----------

def test_event_formatting_only_terminal_states(bot):
    assert bot.format_event({"type": "task", "task_id": 1, "state": "DOWNLOADING"}) is None
    v = bot.format_event({"type": "task", "task_id": 1, "state": "VERIFIED"})
    assert v is not None and "VERIFIED" in v
    f = bot.format_event({"type": "task", "task_id": 2, "state": "FAILED", "error_code": "TRANSFER_FAILED"})
    assert f is not None and "TRANSFER_FAILED" in f
    s = bot.format_event({"type": "scan", "scan_run_id": 3, "state": "COMPLETE", "coverage": "COMPLETE_OBSERVED"})
    assert s is not None and "COMPLETE_OBSERVED" in s
    a = bot.format_event({"type": "auth", "message": "需要重新认证"})
    assert a is not None and "重新认证" in a


def test_on_event_sends_to_all_allowed_chats(bot):
    bot.allowed.add(43)
    bot.on_event({"type": "task", "task_id": 9, "state": "FAILED", "error_code": "SIZE_MISMATCH"})
    assert {chat for chat, _ in bot._sent} == {42, 43}
    assert all("#9" in text for _, text in bot._sent)


# ---------- ChannelManager 扇出与多渠道扩展 ----------

class RecordingChannel(Channel):
    """测试桩：记录收到的事件 —— 证明新渠道只需继承 Channel 即可接入。"""

    name = "recording"

    def __init__(self):
        self.received: list[dict] = []

    def on_event(self, event):
        self.received.append(event)


class StubInteractive(InteractiveChannel):
    name = "stub"

    def __init__(self):
        self.commands: list[str] = []

    def on_event(self, event):
        pass

    def handle_command(self, text, sender_id):
        self.commands.append((text, sender_id))
        return "ok"


def test_manager_fans_out_events_to_all_channels(container):
    hub = EventHub()
    manager = ChannelManager(hub)
    c1, c2 = RecordingChannel(), RecordingChannel()
    manager.register(c1)
    manager.register(c2)
    manager.start()
    try:
        hub.publish("scan", {"scan_run_id": 1, "state": "COMPLETE", "coverage": "COMPLETE_OBSERVED"})
        import time

        deadline = time.monotonic() + 2
        while (len(c1.received) == 0 or len(c2.received) == 0) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert c1.received and c2.received
        assert c1.received[0]["type"] == "scan"
    finally:
        manager.stop()


def test_manager_survives_single_channel_failure(container):
    class ExplodingChannel(Channel):
        name = "exploding"

        def on_event(self, event):
            raise RuntimeError("boom")

    hub = EventHub()
    manager = ChannelManager(hub)
    boom, healthy = ExplodingChannel(), RecordingChannel()
    manager.register(boom)
    manager.register(healthy)
    manager.start()
    try:
        hub.publish("task", {"task_id": 1, "state": "VERIFIED"})
        import time

        deadline = time.monotonic() + 2
        while not healthy.received and time.monotonic() < deadline:
            time.sleep(0.01)
        assert healthy.received  # 单渠道故障不影响其他渠道
    finally:
        manager.stop()


def test_build_channels_disabled_without_config(container, tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_IDS", raising=False)
    manager = build_channels(container, config_dir=str(tmp_path))
    assert manager.channels == []
    manager.start()  # 无渠道 start 为无操作
    manager.stop()


def test_build_channels_enables_telegram(container, tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "abc")
    monkeypatch.setenv("TELEGRAM_CHAT_IDS", "42")
    manager = build_channels(container, config_dir=str(tmp_path))
    assert len(manager.channels) == 1
    assert manager.channels[0].name == "telegram"


# ---------- 配置解析 ----------

def test_resolve_config_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "abc")
    monkeypatch.setenv("TELEGRAM_CHAT_IDS", "42, 43;bad")
    token, chats, source = resolve_telegram_config(config_dir=str(tmp_path))
    assert token == "abc"
    assert chats == [42, 43]
    assert source == "env"


def test_resolve_config_from_file(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_IDS", raising=False)
    (tmp_path / "telegram.token").write_text("filetoken\n")
    (tmp_path / "telegram.chat_ids").write_text("77\n")
    token, chats, source = resolve_telegram_config(config_dir=str(tmp_path))
    assert token == "filetoken"
    assert chats == [77]
    assert source == "file"


def test_resolve_config_empty_when_unset(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_IDS", raising=False)
    token, chats, source = resolve_telegram_config(config_dir=str(tmp_path))
    assert token is None and chats == [] and source == "none"
