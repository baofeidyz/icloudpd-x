"""WebhookChannel：把通知阶段事件投递到用户配置的 HTTP 端点。

线程模型（为什么要自带投递线程）：
ChannelManager 在唯一的扇出线程上【同步】调用每个渠道的 on_event。
若在此直接发 HTTP，一个慢端点（或超时 60s）会拖住同线程上的 Telegram
推送与流式进度编辑。因此 on_event 只做「过滤 + 入队」，立即返回；
HTTP 在本渠道独立的投递线程里串行执行（同一端点保证顺序，便于对端去重）。

可靠性取舍：队列为内存有界（默认 200 条），满时丢弃【最旧】的待投递并
记警告——备份完成是低频事件，正常情况远不会触顶；触顶说明端点长时间
不可达，此时保住最新一次比补发陈旧通知更有价值。进程重启丢队列：
本渠道定位是「通知」而非「可靠投递」，不做持久化重试。
"""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Callable
from typing import Any

from backend.app.channel.base import Channel
from backend.app.channel.webhook.delivery import send
from backend.app.channel.webhook.models import STAGES

logger = logging.getLogger(__name__)

QUEUE_MAX = 200
# stop() 投入队列的唤醒哨兵（身份比较，不会与投递项 dict 混淆）
_WAKE = object()


class WebhookChannel(Channel):
    name = "webhook"

    def __init__(
        self,
        endpoints_fn: Callable[[], list[dict[str, Any]]],
        *,
        sender: Callable[..., dict[str, Any]] = send,
    ) -> None:
        """endpoints_fn：每次投递时【现读】配置（保存即生效，无需重启渠道）。"""
        self._endpoints_fn = endpoints_fn
        self._sender = sender
        self._queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=QUEUE_MAX)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    # ---------- Channel 接口 ----------

    def start(self) -> None:
        with self._lock:
            if self._thread is not None:
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="webhook-delivery", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            thread = self._thread
            self._thread = None
        if thread is None:
            return
        self._stop.set()
        # 唤醒正阻塞在 get(timeout) 上的投递线程：否则关停要白等一个超时周期
        try:
            self._queue.put_nowait(_WAKE)
        except queue.Full:  # 队列满时线程本来就不会阻塞在 get 上
            pass
        thread.join(timeout=5)

    def on_event(self, event: dict[str, Any]) -> None:
        """扇出线程调用：只过滤 + 入队，绝不在此时发 HTTP。"""
        etype = event.get("type")
        if etype not in {stage["event_type"] for stage in STAGES.values()}:
            return
        targets = [
            ep for ep in self._safe_endpoints() if ep.get("enabled", True) and self._matches(ep, event)
        ]
        if not targets:
            return
        for endpoint in targets:
            self._enqueue({"endpoint": endpoint, "event": dict(event)})

    # ---------- 阶段匹配 ----------

    @staticmethod
    def _matches(endpoint: dict[str, Any], event: dict[str, Any]) -> bool:
        etype = event.get("type")
        for stage in endpoint.get("stages", []):
            spec = STAGES.get(stage)
            if spec is None:
                continue
            if spec["event_type"] != etype:
                continue
            # 「备份完成」阶段只认 completed 状态（未来若有 failed/cancelled 另立阶段）
            if etype == "sync" and event.get("state") != "completed":
                continue
            return True
        return False

    def _safe_endpoints(self) -> list[dict[str, Any]]:
        try:
            return list(self._endpoints_fn() or [])
        except Exception:  # noqa: BLE001 —— 配置读取失败不应拖垮扇出线程
            logger.exception("webhook endpoints unavailable")
            return []

    def _enqueue(self, item: dict[str, Any]) -> None:
        while True:
            try:
                self._queue.put_nowait(item)
                return
            except queue.Full:
                try:
                    self._queue.get_nowait()  # 挤掉最旧的待投递
                except queue.Empty:  # pragma: no cover —— 并发消费者已取空
                    pass
                logger.warning("webhook delivery queue full; dropped the oldest pending notification")

    # ---------- 投递线程 ----------

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is _WAKE:  # stop() 的唤醒哨兵：立即退出，不再投递
                break
            self._deliver(item)
            # 让 item 标记为完成，避免 stop 后 join 前队列统计失真
            try:
                self._queue.task_done()
            except ValueError:  # pragma: no cover
                pass

    def _deliver(self, item: dict[str, Any]) -> dict[str, Any]:
        endpoint = item["endpoint"]
        try:
            result = self._sender(endpoint, _context(item["event"]))
        except Exception:  # noqa: BLE001 —— 单次投递异常绝不杀死投递线程
            logger.exception("webhook delivery crashed for endpoint %s", endpoint.get("id"))
            return {"success": False, "error": {"kind": "error", "detail": "internal error"}}
        if result.get("success"):
            logger.info("webhook delivered: endpoint=%s %s", endpoint.get("id"), _summary(result))
        else:
            logger.warning("webhook failed: endpoint=%s %s", endpoint.get("id"), _summary(result))
        return result

    # ---------- 诊断 ----------

    def pending(self) -> int:
        return self._queue.qsize()

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()


def _context(event: dict[str, Any]) -> dict[str, Any]:
    """事件 → 模板上下文：顶层展开常用字段，``event`` 指向完整载荷。

    与 STAGES[*]["variables"] 中声明的变量一一对应。
    """
    ctx = dict(event)
    ctx["event"] = event
    return ctx


def _summary(result: dict[str, Any]) -> str:
    if result.get("success"):
        return f"status={result.get('status')} in {result.get('duration_ms')}ms"
    err = result.get("error") or {}
    return f"kind={err.get('kind')} status={result.get('status')} detail={err.get('detail')}"
