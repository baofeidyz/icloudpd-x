"""WebhookChannel：扇出线程只过滤+入队，HTTP 在独立投递线程（慢端点不拖住他人）。

锁定：
- on_event 立即返回，即便 sender 阻塞（不阻塞扇出线程）
- 阶段匹配：只投递命中阶段且启用的端点；配置每次现读（热生效）
- 串行且保序（同一端点的通知顺序可预期）
- 队列满丢弃最旧并保住最新
- stop 及时唤醒（不白等超时周期），停止后不再投递
"""

from __future__ import annotations

import threading
import time

from backend.app.channel.webhook.channel import WebhookChannel

SYNC = {"type": "sync", "state": "completed", "verified": 1, "failed": 0, "has_failures": False, "auth_required": 0}


def _ep(endpoint_id: str, **overrides):  # noqa: ANN001
    return {"id": endpoint_id, "kind": "generic", "enabled": True, "stages": ["backup_completed"],
            "method": "POST", "url": "http://x/", "headers": {}, "body": "", "timeout_seconds": 5, **overrides}


def _ok(endpoint, context, **kw):  # noqa: ANN001, ANN202, ANN003
    return {"success": True, "status": 200, "duration_ms": 1, "response": None, "error": None}


def _wait(fn, timeout=2.0):  # noqa: ANN001, ANN202
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if fn():
            return True
        time.sleep(0.01)
    return False


def test_on_event_never_blocks_even_if_sender_hangs():
    release = threading.Event()
    entered = threading.Event()

    def slow(endpoint, context, **kw):  # noqa: ANN001, ANN202, ANN003
        entered.set()
        release.wait(5)
        return _ok(endpoint, context)

    channel = WebhookChannel(lambda: [_ep("a")], sender=slow)
    channel.start()
    try:
        t0 = time.monotonic()
        for _ in range(5):
            channel.on_event(dict(SYNC))
        elapsed = time.monotonic() - t0
        assert elapsed < 0.2, f"on_event blocked for {elapsed:.3f}s (fan-out thread would stall)"
        assert entered.wait(1.0)  # 请求确实在投递线程里发出了
    finally:
        release.set()
        channel.stop()


def test_only_matching_enabled_endpoints_receive_events():
    delivered: list[str] = []

    def rec(endpoint, context, **kw):  # noqa: ANN001, ANN202, ANN003
        delivered.append(endpoint["id"])
        return _ok(endpoint, context)

    endpoints = [_ep("hit"), _ep("disabled", enabled=False), _ep("other-stage", stages=[])]
    channel = WebhookChannel(lambda: endpoints, sender=rec)
    channel.start()
    try:
        channel.on_event(dict(SYNC))
        assert _wait(lambda: delivered == ["hit"])
        # 非完成状态 / 无关事件类型不投递
        channel.on_event({**SYNC, "state": "failed"})
        channel.on_event({"type": "scan", "state": "COMPLETE"})
        channel.on_event({"type": "task", "task_id": 1, "state": "VERIFIED"})
        time.sleep(0.15)
        assert delivered == ["hit"]
    finally:
        channel.stop()


def test_config_is_read_at_delivery_time_so_edits_apply_without_restart():
    endpoints = [_ep("a")]
    delivered: list[str] = []

    def rec(endpoint, context, **kw):  # noqa: ANN001, ANN202, ANN003
        delivered.append(endpoint["id"])
        return _ok(endpoint, context)

    channel = WebhookChannel(lambda: endpoints, sender=rec)
    channel.start()
    try:
        channel.on_event(dict(SYNC))
        assert _wait(lambda: delivered == ["a"])
        endpoints.append(_ep("b"))  # 热新增：a 仍启用，两者都收到
        channel.on_event(dict(SYNC))
        assert _wait(lambda: delivered == ["a", "a", "b"])
        endpoints[0]["enabled"] = False  # 热禁用 a：此后只有 b 收到
        channel.on_event(dict(SYNC))
        assert _wait(lambda: delivered == ["a", "a", "b", "b"])
    finally:
        channel.stop()


def test_endpoint_config_read_failure_does_not_propagate_to_fan_out_thread():
    def broken():  # noqa: ANN202
        raise RuntimeError("store unreadable")

    channel = WebhookChannel(broken, sender=_ok)
    channel.on_event(dict(SYNC))  # 不抛错：扇出线程不能被配置故障拖垮


def test_deliveries_are_serial_and_in_order():
    order: list[int] = []
    lock = threading.Lock()

    def rec(endpoint, context, **kw):  # noqa: ANN001, ANN202, ANN003
        with lock:
            order.append(context["verified"])
        return _ok(endpoint, context)

    channel = WebhookChannel(lambda: [_ep("a")], sender=rec)
    channel.start()
    try:
        for n in range(8):
            channel.on_event({**SYNC, "verified": n})
        assert _wait(lambda: len(order) == 8)
        assert order == list(range(8))
    finally:
        channel.stop()


def test_full_queue_drops_oldest_and_keeps_newest():
    """队列满时丢最旧、保最新。时序确定化：等线程【确实】阻塞在首条上后再灌队列。"""
    release = threading.Event()
    in_flight = threading.Event()
    got: list[int] = []

    def slow(endpoint, context, **kw):  # noqa: ANN001, ANN202, ANN003
        got.append(context["verified"])
        if context["verified"] == 0:
            in_flight.set()
            release.wait(5)
        return _ok(endpoint, context)

    channel = WebhookChannel(lambda: [_ep("a")], sender=slow)
    channel._queue.maxsize = 3
    channel.start()
    try:
        channel.on_event({**SYNC, "verified": 0})
        assert in_flight.wait(1.0)  # #0 已被取出并阻塞在 sender 里（占「在途」位）
        for n in range(1, 7):  # 队列容量 3：依次挤掉 1、2、3
            channel.on_event({**SYNC, "verified": n})
        time.sleep(0.1)
        release.set()
        assert _wait(lambda: len(got) == 4)
        time.sleep(0.1)
        assert got == [0, 4, 5, 6]  # 在途 1 条 + 队列里最新的 3 条，顺序不变
    finally:
        release.set()
        channel.stop()


def test_stop_wakes_promptly_and_nothing_is_delivered_afterwards():
    release = threading.Event()
    got: list[int] = []

    def slow(endpoint, context, **kw):  # noqa: ANN001, ANN202, ANN003
        release.wait(5)
        got.append(context["verified"])
        return _ok(endpoint, context)

    channel = WebhookChannel(lambda: [_ep("a")], sender=slow)
    channel.start()
    channel.on_event(dict(SYNC))  # 空闲线程阻塞在 get(timeout) 上
    time.sleep(0.05)
    t0 = time.monotonic()
    release.set()
    channel.stop()
    stopped_in = time.monotonic() - t0
    assert stopped_in < 0.4, f"stop took {stopped_in:.3f}s (should be woken, not wait out the timeout)"
    assert not channel.is_running()
    channel.on_event({**SYNC, "verified": 99})  # 停止后入队不会被投递（线程已退出）
    time.sleep(0.15)
    assert 99 not in got


def test_start_is_idempotent():
    channel = WebhookChannel(lambda: [], sender=_ok)
    channel.start()
    first = channel._thread
    channel.start()
    assert channel._thread is first
    channel.stop()
    assert not channel.is_running()
    channel.stop()  # 重复 stop 无副作用
