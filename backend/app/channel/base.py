"""消息渠道抽象基类与渠道管理器。

设计（spec：telegram-bot / 后续渠道扩展）：
- PushChannel：纯推送渠道 —— 接收事件、格式化、发送（如 webhook/邮件）。
- InteractiveChannel：可交互渠道 —— 额外处理入站命令并回复（如 Telegram）。
- ChannelManager：统一持有事件循环 —— 订阅 EventHub 一次，把事件扇出给全部
  已启用渠道；渠道自身不各自订阅 hub。

新增渠道的步骤：
1. 继承 PushChannel（或 InteractiveChannel），实现 format_event / send / start / stop；
2. 在 channels 模块的 build_channels() 里按配置注册；
3. 命令语义必须与 REST API 一致；事件内容必须经统一脱敏层。
"""

from __future__ import annotations

import logging
import threading
from abc import ABC, abstractmethod
from typing import Any

from backend.app.events import EventHub

logger = logging.getLogger(__name__)

# 事件类型 → 图标（渠道可覆盖自有格式化，此为共享默认）
DEFAULT_ICONS: dict[str, str] = {
    "task": "⇣",
    "scan": "⟳",
    "auth": "🔑",
    "verify": "✓",
}


class Channel(ABC):
    """消息渠道基类。name 为渠道标识（日志/指标用）。"""

    name: str = "base"

    def start(self) -> None:  # noqa: B027 —— 默认无操作是有意设计（纯推送渠道无需启动）
        """启动渠道（如开启轮询线程）。默认无操作（纯推送渠道可能无需启动）。"""

    def stop(self) -> None:  # noqa: B027 —— 同上
        """停止渠道。默认无操作。"""

    @abstractmethod
    def on_event(self, event: dict[str, Any]) -> None:
        """处理一条事件：格式化 + 发送。过滤规则（如只推终态）由渠道自行决定。"""

    def format_event(self, event: dict[str, Any]) -> str | None:
        """共享的默认事件格式化（脱敏后的文本）；返回 None 表示该渠道对此事件不感兴趣。"""
        from backend.app.observability.redaction import redact_text

        etype = event.get("type")
        if etype == "task":
            state = event.get("state", "")
            if state not in {"VERIFIED", "FAILED", "AUTH_REQUIRED"}:
                return None
            mark = "✅" if state == "VERIFIED" else ("🔑" if state == "AUTH_REQUIRED" else "❌")
            detail = f" · {event.get('error_code')}" if event.get("error_code") else ""
            return f"{mark} 任务 #{event.get('task_id')} → {state}{detail}"
        if etype == "scan":
            return (
                f"⟳ 扫描 #{event.get('scan_run_id')} 完成：{event.get('state')}"
                f" / 覆盖 {event.get('coverage')}"
            )
        if etype == "auth":
            return f"🔑 {event.get('message', '需要重新认证（WebUI → iCloud 认证）')}"
        if etype == "verify":
            return f"✓ 校验完成：{event.get('summary', '')}"
        _ = redact_text(str(event))  # 兜底脱敏校验（不外发原始事件）
        return None


class InteractiveChannel(Channel):
    """可交互渠道：在 on_event 之外还能处理入站命令并回复。"""

    @abstractmethod
    def handle_command(self, text: str, sender_id: str) -> str | None:
        """处理一条命令文本，返回回复内容；未授权发送方返回 None。"""


class ChannelManager:
    """渠道集合的宿主：单一事件循环，扇出给全部渠道；统一启停。"""

    def __init__(self, hub: EventHub) -> None:
        self.hub = hub
        self.channels: list[Channel] = []
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def register(self, channel: Channel) -> None:
        self.channels.append(channel)

    def start(self) -> None:
        if not self.channels:
            # 事件循环照常启动：渠道可能稍后经 WebUI 热配置/ensure_started 注册
            logger.info("no message channels configured")
        for channel in self.channels:
            channel.start()
            logger.info("channel started: %s", channel.name)
        self._thread = threading.Thread(
            target=self._event_loop, name="channel-events", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        for channel in self.channels:
            channel.stop()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _event_loop(self) -> None:
        q = self.hub.subscribe()
        import queue as _queue

        while not self._stop.is_set():
            try:
                event = q.get(timeout=2)
            except _queue.Empty:
                continue
            for channel in self.channels:
                try:
                    channel.on_event(event)
                except Exception:  # noqa: BLE001 —— 单渠道故障不影响其他渠道
                    logger.exception("channel %s failed to handle event", channel.name)
