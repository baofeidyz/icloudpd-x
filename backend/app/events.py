"""统一事件通道（线程安全）：SSE 与 Telegram Bot 共享同一事件源。

事件类型：task / scan / scan_progress / plan / auth / verify / telegram。
发布方：TaskQueue（任务终态）、ServiceContainer（扫描）、Adapter 认证编排。
订阅方：SSE 端点（async 桥接）、TelegramBot 转发线程。

约束：事件内容经脱敏层（绝不含密码/验证码/cookie/签名 URL）；
慢消费者丢弃旧事件（阻塞发布方是不可接受的）。
"""

from __future__ import annotations

import queue
import threading
from datetime import UTC, datetime
from typing import Any


class EventHub:
    def __init__(self, max_queue: int = 500) -> None:
        self._subs: list[queue.Queue] = []
        self._lock = threading.Lock()
        self._max_queue = max_queue
        self._state_version = 0

    @property
    def state_version(self) -> int:
        """数据版本号：每发布一个事件 +1（scan_progress 是逐页日志，不计入）。

        供读缓存判断失效（刷新页面 ≠ 扫描，展示数据不必每次重算）。
        """
        return self._state_version

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=self._max_queue)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        event = {
            "type": event_type,
            "time": datetime.now(UTC).isoformat(),
            **payload,
        }
        with self._lock:
            subs = list(self._subs)
            if event_type != "scan_progress":
                self._state_version += 1
        for q in subs:
            try:
                q.put_nowait(event)
            except queue.Full:
                # 慢消费者：丢最旧补最新
                try:
                    q.get_nowait()
                    q.put_nowait(event)
                except (queue.Empty, queue.Full):
                    pass
