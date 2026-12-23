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
    b._edits: list[tuple[int, int, str]] = []
    # 流式推送需要 message_id：stub 返回递增 int；编辑记录进 _edits
    b._send = lambda chat, text: (b._sent.append((chat, text)) or len(b._sent))  # type: ignore[method-assign]
    b._edit = lambda chat, mid, text: (b._edits.append((chat, mid, text)) or True)  # type: ignore[method-assign]
    return b


# ---------- Telegram 命令 ----------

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


def test_command_replies_follow_ui_language(bot, monkeypatch):
    """命令回复文案跟随 ui_language：en 下 /pause、未知命令、帮助均为英文。"""
    from backend.app.channel import telegram as tg

    monkeypatch.setattr(tg, "resolve_ui_language", lambda c: "en")
    assert bot.handle_command("/pause", "42") == "⏸ Backup paused. Send /resume to continue."
    assert bot.handle_command("/resume", "42") == "▶️ Backup resumed."
    assert bot.handle_command("/nonsense", "42") is not None
    assert "Unknown command" in bot.handle_command("/nonsense", "42")
    assert "/status — backup status & completeness" in bot.handle_command("/help", "42")
    # /status 的结论词也本地化（evaluator 中文枚举 → 英文）
    reply = bot.handle_command("/status", "42")
    assert "📊 iCloudPD X status" in reply and "Conclusion:" in reply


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


# ---------- 过程信息流式推送（扫描/同步：一条消息反复编辑，不连环发新消息）----------

def _unthrottle(bot):
    """测试时钟走真实时间：把节流窗口清零，让下一次过程更新立即可发。"""
    bot._last_process_push = 0.0


def test_scan_progress_streams_via_single_message(bot):
    # 开始：新建流式消息
    bot.on_event({"type": "scan_progress", "phase": "started", "scan_run_id": 7,
                  "library": "primary", "expected_total": 89})
    assert len(bot._sent) == 1 and "扫描进行中" in bot._sent[0][1] and "#7" in bot._sent[0][1]
    # 过程：编辑同一条消息，不新增
    _unthrottle(bot)
    bot.on_event({"type": "scan_progress", "phase": "scanning", "scan_run_id": 7,
                  "pages_done": 3, "observed_unique": 40})
    assert len(bot._sent) == 1
    assert len(bot._edits) == 1 and "已扫 3 页" in bot._edits[0][2]
    # 间隔内的更新被节流丢弃
    bot.on_event({"type": "scan_progress", "phase": "scanning", "scan_run_id": 7,
                  "pages_done": 4, "observed_unique": 50})
    assert len(bot._edits) == 1
    # done：关流（结果由 scan 终态事件单独推送）
    bot.on_event({"type": "scan_progress", "phase": "done", "scan_run_id": 7})
    assert bot._streams.get("scan") is None


def test_sync_start_and_progress_stream(bot, container):
    container.queue.counts_by_state.return_value = {"PENDING": 10, "VERIFIED": 5}
    bot.on_event({"type": "plan", "scan_run_id": 3, "library": "primary"})
    assert len(bot._sent) == 1 and "备份开始" in bot._sent[0][1] and "待处理 10" in bot._sent[0][1]
    # 过程：编辑同一条消息；成功不逐条推送
    container.queue.counts_by_state.return_value = {"PENDING": 9, "VERIFIED": 6}
    _unthrottle(bot)
    bot.on_event({"type": "task", "task_id": 1, "state": "VERIFIED"})
    assert len(bot._sent) == 1  # VERIFIED 不新增消息
    assert len(bot._edits) == 1 and "本次成功 1" in bot._edits[0][2]
    # 失败仍逐条即时可见
    container.queue.counts_by_state.return_value = {"PENDING": 9, "VERIFIED": 5, "FAILED": 1}
    bot.on_event({"type": "task", "task_id": 2, "state": "FAILED", "error_code": "TRANSFER_FAILED"})
    assert len(bot._sent) == 2 and "TRANSFER_FAILED" in bot._sent[1][1]


def test_sync_completion_edits_stream_to_final_summary(bot, container):
    # 基线（plan 时）：历史 VERIFIED=5、PENDING=10 —— 完成汇总按本次增量
    container.queue.counts_by_state.return_value = {"PENDING": 10, "VERIFIED": 5}
    bot.on_event({"type": "plan", "scan_run_id": 3, "library": "primary"})
    container.queue.counts_by_state.return_value = {"VERIFIED": 15}  # 队列清空
    bot.on_event({"type": "task", "task_id": 1, "state": "VERIFIED"})
    # 「备份完成」由服务层 SyncCompletionWatcher 判定并在该 task 之后发布 sync 事件；
    # 渠道自身不判定：队列清空后不得自行推进度/收尾
    assert len(bot._edits) == 0
    bot.on_event({"type": "sync", "state": "completed", "verified": 10, "failed": 0,
                  "has_failures": False, "auth_required": 0})
    # 完成汇总原位编辑流消息（不受节流限制），不再发新消息
    assert bot._streams.get("sync") is None
    assert len(bot._sent) == 1
    assert len(bot._edits) == 1 and "备份完成" in bot._edits[0][2]
    assert "成功 10" in bot._edits[0][2]  # 增量 15-5，不把历史累计算进本次


def test_sync_without_explicit_start_uses_honest_baseline(bot, container):
    # 手动重试单条（无 plan 信号）：以首次事件时计数为基线，不虚报
    container.queue.counts_by_state.return_value = {"PENDING": 1, "FAILED": 7}
    bot.on_event({"type": "task", "task_id": 1, "state": "FAILED", "error_code": "X"})
    container.queue.counts_by_state.return_value = {"VERIFIED": 1, "FAILED": 7}
    bot.on_event({"type": "task", "task_id": 2, "state": "VERIFIED"})
    bot.on_event({"type": "sync", "state": "completed", "verified": 1, "failed": 0,
                  "has_failures": False, "auth_required": 0})
    final = bot._edits[-1][2]
    assert "备份完成" in final and "成功 1" in final and "失败 0" in final


# ---------- 进度始终在最新消息里（用户发言 / bot 回复后重发流式进度） ----------


class ChatTransport:
    """按会话递增 message_id 的 fake transport：sent / edits 记录全量调用。"""

    def __init__(self) -> None:
        self.sent: list[tuple[int, int, str]] = []  # (chat_id, message_id, text)
        self.edits: list[tuple[int, int, str]] = []
        self._next: dict[int, int] = {}

    def get_updates(self, offset: int, timeout: int) -> dict:
        return {"result": []}

    def send_message(self, chat_id: int, text: str) -> int:
        mid = self._next[chat_id] = self._next.get(chat_id, 0) + 1
        self.sent.append((chat_id, mid, text))
        return mid

    def edit_message_text(self, chat_id: int, message_id: int, text: str) -> bool:
        self.edits.append((chat_id, message_id, text))
        return True


@pytest.fixture()
def chat_bot(container):
    transport = ChatTransport()
    b = TelegramChannel(container=container, token="TEST-TOKEN", allowed_chat_ids=[42], transport=transport)
    b.transport = transport
    return b


def _user_says(bot, message_id: int, text: str = "在吗", chat_id: int = 42) -> None:
    bot._handle_message({"message_id": message_id, "chat": {"id": chat_id}, "text": text})


def test_progress_resent_as_latest_after_user_message(chat_bot, container):
    """同步中用户发言：进度重发为新消息，后续编辑的是这条新消息而不是被顶上去的旧消息。"""
    bot = chat_bot
    container.queue.counts_by_state.return_value = {"PENDING": 10, "VERIFIED": 5}
    bot.on_event({"type": "plan", "scan_run_id": 3, "library": "primary"})
    progress_mid = bot.transport.sent[-1][1]
    assert "备份开始" in bot.transport.sent[-1][2]

    # 用户发言（message_id 在进度之后）+ bot 回复 → 进度立即重发到最下面
    _user_says(bot, progress_mid + 1)
    resent = bot.transport.sent[-1]
    assert resent[0] == 42 and resent[1] == progress_mid + 2
    assert "备份开始" in resent[2] and "待处理 10" in resent[2]

    # 后续进度只编辑新消息；旧消息不再被编辑，也不再新增消息
    container.queue.counts_by_state.return_value = {"PENDING": 9, "VERIFIED": 6}
    _unthrottle(bot)
    bot.on_event({"type": "task", "task_id": 1, "state": "VERIFIED"})
    assert len(bot.transport.sent) == 3
    assert [(c, m) for c, m, _ in bot.transport.edits] == [(42, progress_mid + 2)]
    assert "本次成功 1" in bot.transport.edits[0][2]


def test_progress_resent_without_bot_reply(chat_bot, container):
    """即使 bot 不回复（命令无输出），只要用户发了消息，进度也会重发为最新一条。"""
    bot = chat_bot
    container.queue.counts_by_state.return_value = {"PENDING": 10, "VERIFIED": 5}
    bot.on_event({"type": "plan", "scan_run_id": 3, "library": "primary"})
    progress_mid = bot.transport.sent[-1][1]
    bot.handle_command = lambda text, sender: None  # type: ignore[method-assign]

    _user_says(bot, progress_mid + 1)

    # 没有 bot 回复：重发的进度直接排在用户消息之后
    assert [(m, "备份开始" in t) for _, m, t in bot.transport.sent] == [(progress_mid, True), (progress_mid + 1, True)]


def test_bot_notice_buries_progress_and_progress_follows(chat_bot, container):
    """bot 自己推送的消息（失败通知）同样会顶掉进度：进度立即重发，不等节流窗口。"""
    bot = chat_bot
    container.queue.counts_by_state.return_value = {"PENDING": 10, "VERIFIED": 5}
    bot.on_event({"type": "plan", "scan_run_id": 3, "library": "primary"})
    progress_mid = bot.transport.sent[-1][1]

    container.queue.counts_by_state.return_value = {"PENDING": 9, "VERIFIED": 5, "FAILED": 1}
    bot.on_event({"type": "task", "task_id": 2, "state": "FAILED", "error_code": "TRANSFER_FAILED"})  # 节流窗口内
    texts = [t for _, _, t in bot.transport.sent]
    assert len(texts) == 3
    assert "TRANSFER_FAILED" in texts[1] and "失败 1" in texts[2]  # 失败通知在前，进度重发在后

    container.queue.counts_by_state.return_value = {"PENDING": 8, "VERIFIED": 6, "FAILED": 1}
    _unthrottle(bot)
    bot.on_event({"type": "task", "task_id": 3, "state": "VERIFIED"})
    assert bot.transport.edits[-1][1] == progress_mid + 2  # 编辑的是重发的那条


def test_final_summary_lands_on_latest_message(chat_bot, container):
    """流消息已被顶上去时，完成汇总新发一条（而不是编辑一条埋在上面的旧消息）。"""
    bot = chat_bot
    container.queue.counts_by_state.return_value = {"PENDING": 10, "VERIFIED": 5}
    bot.on_event({"type": "plan", "scan_run_id": 3, "library": "primary"})
    progress_mid = bot.transport.sent[-1][1]
    _user_says(bot, progress_mid + 1)  # 进度已重发为 progress_mid + 2
    # bot 又发了一条通知（如需认证），把进度顶上去；随后队列清空
    bot._send(42, "通知")
    container.queue.counts_by_state.return_value = {"VERIFIED": 15}
    bot.on_event({"type": "task", "task_id": 1, "state": "VERIFIED"})
    bot.on_event({"type": "sync", "state": "completed", "verified": 10, "failed": 0,
                  "has_failures": False, "auth_required": 0})

    last = bot.transport.sent[-1]
    assert last[1] == progress_mid + 4 and "备份完成" in last[2]
    assert bot._streams.get("sync") is None


def test_progress_resend_is_per_chat(chat_bot, container):
    """多会话：只有出现新消息的会话重发；其余会话继续原位编辑同一条。"""
    transport = ChatTransport()
    bot = TelegramChannel(container=container, token="TEST-TOKEN", allowed_chat_ids=[42, 43], transport=transport)
    container.queue.counts_by_state.return_value = {"PENDING": 10, "VERIFIED": 5}
    bot.on_event({"type": "plan", "scan_run_id": 3, "library": "primary"})
    assert [(c, m) for c, m, _ in transport.sent] == [(42, 1), (43, 1)]

    _user_says(bot, 2, chat_id=42)

    assert [(c, m) for c, m, _ in transport.sent] == [(42, 1), (43, 1), (42, 2), (42, 3)]
    assert "备份开始" in transport.sent[-1][2]  # 42：重发的进度在最下面
    container.queue.counts_by_state.return_value = {"PENDING": 9, "VERIFIED": 6}
    _unthrottle(bot)
    bot.on_event({"type": "task", "task_id": 1, "state": "VERIFIED"})
    assert len(transport.sent) == 4
    assert sorted((c, m) for c, m, _ in transport.edits) == [(42, 3), (43, 1)]


def test_scan_progress_resent_after_user_message(chat_bot):
    """扫描流同理：用户发言后扫描进度重发为最新一条。"""
    bot = chat_bot
    bot.on_event({"type": "scan_progress", "phase": "started", "scan_run_id": 7,
                  "library": "primary", "expected_total": 89})
    scan_mid = bot.transport.sent[-1][1]

    _user_says(bot, scan_mid + 1)

    resent = bot.transport.sent[-1]
    assert resent[1] == scan_mid + 2 and "扫描进行中" in resent[2]


def test_progress_stays_single_message_without_new_inbound(chat_bot, container):
    """没有新消息时行为不变：始终编辑同一条，不新增消息。"""
    bot = chat_bot
    container.queue.counts_by_state.return_value = {"PENDING": 10, "VERIFIED": 5}
    bot.on_event({"type": "plan", "scan_run_id": 3, "library": "primary"})
    for pending, verified in ((9, 6), (8, 7), (7, 8)):
        container.queue.counts_by_state.return_value = {"PENDING": pending, "VERIFIED": verified}
        _unthrottle(bot)
        bot.on_event({"type": "task", "task_id": 1, "state": "VERIFIED"})
    assert len(bot.transport.sent) == 1
    assert {m for _, m, _ in bot.transport.edits} == {bot.transport.sent[0][1]}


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
