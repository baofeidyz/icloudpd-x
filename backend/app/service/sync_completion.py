"""备份完成信号（通知阶段「备份完成」的唯一判定点）。

背景：此前「备份完成」只存在于 Telegram 渠道内部（收到 task 事件后查队列，
活动任务归零即视为完成）。事件总线上没有这个信号，其他通知渠道（webhook）
无从订阅。本模块把同一判定上移到服务层并发布 ``sync`` 事件：

    hub.publish("sync", {"state": "completed", "verified": n, "failed": n, ...})

口径（与既有 Telegram 行为逐条一致，不改变用户可见语义）：
- 开始信号 = ``plan`` 事件（显式「开始备份」）。无开始信号时（手动重试单条、
  重启后继续跑遗留任务）以首次 task 事件时的计数为基线诚实统计。
- 完成 = 活动任务（PENDING/DOWNLOADING/VERIFYING/RETRY_WAIT）归零。失败任务
  退避期间仍为 RETRY_WAIT（活动状态），因此「全部重试耗尽」同样归零——
  载荷以 ``has_failures`` 如实标注，是否视为成功由订阅方决定。
- 认证冻结（AUTH_REQUIRED）的任务不是活动状态：全部任务都卡在认证时同样
  归零，载荷以 ``auth_required`` 计数标注。

订阅方：Telegram 渠道（完成汇总）、Webhook 渠道（备份完成通知）。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

# stop() 投入订阅队列的唤醒哨兵（身份比较，不会与事件 dict 混淆）
_WAKE = object()

ACTIVE_TASK_STATES: frozenset[str] = frozenset(
    {"PENDING", "DOWNLOADING", "VERIFYING", "RETRY_WAIT"}
)


class SyncCompletionWatcher:
    """把 plan/task 事件流折叠为一次「备份完成」信号。

    自带订阅队列与工作线程：判定需要查库（队列计数），不能在发布方
    （worker 线程）或渠道扇出线程上执行——那会把 DB 延迟传导到下载循环。
    ``handle`` 保持为纯同步方法，便于单测直接驱动。
    """

    def __init__(self, hub: Any, counts_fn: Callable[[], dict[str, int]]) -> None:
        self.hub = hub
        self.counts_fn = counts_fn
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._queue: Any = None
        self._thread: threading.Thread | None = None
        # 一轮备份的计数基线（开始时的快照）；_round_open=False 表示当前没有进行中的一轮
        self._baseline: dict[str, int] | None = None
        self._round_open = False

    # ---------- 生命周期 ----------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._queue = self.hub.subscribe()
        self._thread = threading.Thread(
            target=self._loop, name="sync-completion", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        # 唤醒正阻塞在 get(timeout) 上的线程：否则关停要白等一个超时周期
        if self._queue is not None:
            try:
                self._queue.put_nowait(_WAKE)
            except Exception:  # noqa: BLE001
                pass
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        if self._queue is not None:
            self.hub.unsubscribe(self._queue)
            self._queue = None

    # ---------- 判定 ----------

    def _loop(self) -> None:
        import queue as _queue

        while not self._stop.is_set():
            try:
                event = self._queue.get(timeout=1.0)
            except _queue.Empty:
                continue
            if event is _WAKE:  # stop() 的唤醒哨兵
                break
            try:
                self.handle(event)
            except Exception:  # noqa: BLE001 —— 判定是旁路，绝不向上抛
                logger.exception("sync completion watcher failed to handle event")

    def handle(self, event: dict[str, Any]) -> dict[str, Any] | None:
        """处理一条事件；返回已发布的 sync 事件载荷（未触发完成返回 None）。"""
        etype = event.get("type")
        if etype == "plan":
            with self._lock:
                # 上一轮尚未归零又点了「开始备份」（队列里还有活动任务）：
                # 以新基线重新计数，本轮完成信号以最后一次开始为准。
                counts = self._counts()
                if counts is not None:
                    self._baseline = counts
                    self._round_open = True
            return None
        if etype != "task":
            return None
        with self._lock:
            if not self._round_open:
                # 无显式开始信号（手动重试单条 / 重启后继续跑遗留任务）：
                # 这条 task 事件本身已是终态，其增量无法从基线扣除，
                # 以当前计数为基线，诚实统计其后的部分。
                counts = self._counts()
                if counts is not None:
                    self._baseline = counts
                    self._round_open = True
                return None
            counts = self._counts()
            if counts is None:
                return None
            if self._active(counts) > 0:
                return None
            self._round_open = False
            payload = self._build_payload(counts, self._baseline or {})
        # 锁外发布：publish 同步遍历订阅方，持锁发布会与 stop() 抢锁
        self._publish(payload)
        return payload

    @staticmethod
    def _active(counts: dict[str, int]) -> int:
        return sum(v for k, v in counts.items() if k in ACTIVE_TASK_STATES)

    def _counts(self) -> dict[str, int] | None:
        """调用方须已持锁。统计失败返回 None，调用方中止本次判定。

        绝不能把失败当成空计数：空计数的活动任务数为 0，会误发一条
        「备份完成」。宁可少发，不可错发。
        """
        try:
            return dict(self.counts_fn())
        except Exception:  # noqa: BLE001
            logger.warning("sync completion counts unavailable")
            return None

    def _build_payload(self, counts: dict[str, int], base: dict[str, int]) -> dict[str, Any]:
        def delta(key: str) -> int:
            return max(0, counts.get(key, 0) - base.get(key, 0))

        verified = delta("VERIFIED")
        failed = delta("FAILED")
        return {
            "state": "completed",
            "verified": verified,
            "failed": failed,
            "has_failures": failed > 0,
            "auth_required": delta("AUTH_REQUIRED"),
        }

    def _publish(self, payload: dict[str, Any]) -> None:
        try:
            self.hub.publish("sync", payload)
        except Exception as exc:  # noqa: BLE001
            logger.warning("sync completion publish failed: %s", type(exc).__name__)
