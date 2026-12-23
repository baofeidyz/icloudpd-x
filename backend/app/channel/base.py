"""消息渠道抽象基类与渠道管理器（通知机制的骨架）。

事件流：发布方 → EventHub → ChannelManager（单一扇出线程）→ 各渠道 on_event。

渠道分两类：
- Channel（纯推送）：接收事件、自行格式化并发送（如 webhook）。
- InteractiveChannel：额外处理入站命令并回复（如 Telegram）。

ChannelManager：订阅 EventHub 一次，把事件扇出给全部已注册渠道；渠道自身
不各自订阅 hub。渠道可在运行期动态注册/移除（WebUI 热配置、启动后装配），
列表受锁保护。

【扇出线程是同步的】on_event 在扇出线程上被逐个渠道同步调用：任何可能
阻塞的发送（HTTP / 带超时的网络调用）都应在渠道自己的线程里做，
on_event 只做过滤 + 入队——否则一个慢渠道会拖住其后所有渠道。

通知阶段（阶段 → 事件的映射）见 channel/webhook/models.py 的 STAGES；
「备份完成」的判定见 service/sync_completion.py。

新增渠道的步骤：
1. 继承 Channel（或 InteractiveChannel），实现 on_event / start / stop；
2. 在装配处注册到 ChannelManager（WebUI 热配置参照 channel/control.py）；
3. 命令语义必须与 REST API 一致；事件内容必须经统一脱敏层。
"""

from __future__ import annotations

import logging
import queue
import threading
from abc import ABC, abstractmethod
from typing import Any

from backend.app.events import EventHub

logger = logging.getLogger(__name__)

# stop() 投入订阅队列的唤醒哨兵（对象身份比较，不可能与真实事件 dict 混淆）
_WAKE = object()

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
        self._channels: list[Channel] = []
        # 渠道列表受锁保护：扇出线程迭代的同时，控制面可能热重启/注册渠道
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._loop_started = False
        self._wakeup: queue.Queue | None = None  # 扇出线程的订阅队列（stop 时投哨兵唤醒）

    @property
    def channels(self) -> list[Channel]:
        """已注册渠道的【快照】（只读视图）。修改请用 register / unregister。"""
        with self._lock:
            return list(self._channels)

    def register(self, channel: Channel) -> None:
        """注册渠道。管理器已启动时立即启动该渠道（热配置 / 启动后装配）。"""
        with self._lock:
            if any(c is channel for c in self._channels):
                return
            self._channels.append(channel)
            should_start = self._loop_started
        if should_start:
            channel.start()
            logger.info("channel registered and started: %s", channel.name)

    def unregister(self, channel: Channel) -> None:
        with self._lock:
            self._channels = [c for c in self._channels if c is not channel]
        channel.stop()

    def find(self, name: str) -> Channel | None:
        with self._lock:
            return next((c for c in self._channels if c.name == name), None)

    def ensure_running(self) -> None:
        """确保扇出循环在跑（幂等）。供挂在同一管理器上的各渠道各自调用：
        渠道不应对「别的渠道是否已 start 过管理器」做任何假设——否则管理器
        未启动时注册的渠道收不到任何事件，且没有任何报错（静默失效）。
        """
        with self._lock:
            already = self._loop_started and self._thread is not None and self._thread.is_alive()
        if not already:
            self.start()

    def start(self) -> None:
        with self._lock:
            if self._loop_started:
                return  # 幂等
            if not self._channels:
                # 事件循环照常启动：渠道可能稍后经 WebUI 热配置/启动后装配注册
                logger.info("no message channels configured")
            for channel in self._channels:
                channel.start()
                logger.info("channel started: %s", channel.name)
            self._thread = threading.Thread(
                target=self._event_loop, name="channel-events", daemon=True
            )
            self._loop_started = True
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        # 唤醒正阻塞在 get(timeout) 上的扇出线程：否则关停要白等一个超时周期
        if self._wakeup is not None:
            try:
                self._wakeup.put_nowait(_WAKE)
            except Exception:  # noqa: BLE001 —— 队列满/未订阅：线程会按超时自行退出
                pass
        if self._thread is not None:
            self._thread.join(timeout=5)
        with self._lock:
            channels = list(self._channels)
            self._loop_started = False
        for channel in channels:
            channel.stop()

    def _event_loop(self) -> None:
        q = self.hub.subscribe()
        import queue as _queue

        self._wakeup = q
        try:
            while not self._stop.is_set():
                try:
                    event = q.get(timeout=2)
                except _queue.Empty:
                    continue
                if event is _WAKE:  # stop() 的唤醒哨兵，不是事件
                    break
                # 取快照后迭代：期间注册/移除渠道不会抛「迭代中列表已变更」
                for channel in self.channels:
                    try:
                        channel.on_event(event)
                    except Exception:  # noqa: BLE001 —— 单渠道故障不影响其他渠道
                        logger.exception("channel %s failed to handle event", channel.name)
        finally:
            self._wakeup = None
            self.hub.unsubscribe(q)
