"""备份完成信号（SyncCompletionWatcher）：通知阶段「备份完成」的唯一判定点。

口径与重构前的 Telegram 渠道内判定逐条一致；此处锁定：
- 有/无显式开始信号（plan）两种路径的计数基线
- 活动任务归零才发布，且恰好发布一次
- 失败重试耗尽同样归零，以 has_failures 如实标注
- 统计失败绝不误发完成
- 锁/线程之外可纯同步驱动（handle）
"""

from __future__ import annotations

import threading

from backend.app.events import EventHub
from backend.app.service.sync_completion import SyncCompletionWatcher


def _drain(hub_queue):  # noqa: ANN001
    out = []
    while True:
        try:
            out.append(hub_queue.get_nowait())
        except Exception:  # noqa: BLE001 —— queue.Empty
            return out


class Counts:
    """可编排的队列计数：按调用顺序依次返回，最后一项保持。"""

    def __init__(self, *snapshots: dict[str, int]) -> None:
        self.snapshots = list(snapshots)
        self.calls = 0

    def __call__(self) -> dict[str, int]:
        self.calls += 1
        idx = min(self.calls - 1, len(self.snapshots) - 1)
        snap = self.snapshots[idx]
        if isinstance(snap, Exception):
            raise snap
        return dict(snap)


def test_plan_then_drain_publishes_completed_once():
    hub = EventHub()
    q = hub.subscribe()
    counts = Counts(
        {"PENDING": 10, "VERIFIED": 5},  # plan 时基线
        {"PENDING": 9, "VERIFIED": 6},  # 第 1 个任务完成
        {"VERIFIED": 15},  # 队列清空
    )
    w = SyncCompletionWatcher(hub, counts)

    assert w.handle({"type": "plan", "scan_run_id": 3}) is None
    assert w.handle({"type": "task", "task_id": 1, "state": "VERIFIED"}) is None
    payload = w.handle({"type": "task", "task_id": 2, "state": "VERIFIED"})

    assert payload == {
        "state": "completed",
        "verified": 10,
        "failed": 0,
        "has_failures": False,
        "auth_required": 0,
    }
    events = [e for e in _drain(q) if e["type"] == "sync"]
    assert len(events) == 1
    assert events[0]["verified"] == 10 and "time" in events[0]


def test_no_plan_uses_honest_baseline():
    """手动重试单条（无 plan 信号）：以首个 task 事件时的计数为基线。"""
    hub = EventHub()
    hub.subscribe()  # 须有订阅者，否则 publish 不做任何事（这里只验证 handle 的返回值）
    # 首个 task 已是终态（FAILED）：基线含 FAILED=7，其后 VERIFIED 归零 → 成功 1 / 失败 0
    counts = Counts({"PENDING": 1, "FAILED": 7}, {"VERIFIED": 1, "FAILED": 7})
    w = SyncCompletionWatcher(hub, counts)

    assert w.handle({"type": "task", "task_id": 1, "state": "FAILED"}) is None
    payload = w.handle({"type": "task", "task_id": 2, "state": "VERIFIED"})
    assert payload["verified"] == 1 and payload["failed"] == 0


def test_retry_wait_is_active_until_exhausted():
    """失败任务退避中（RETRY_WAIT）仍算进行中；重试耗尽转 FAILED 后才归零。"""
    hub = EventHub()
    hub.subscribe()
    counts = Counts(
        {"PENDING": 2},  # plan
        {"PENDING": 1, "RETRY_WAIT": 1},  # 一个失败进入退避
        {"PENDING": 1, "FAILED": 1},  # 退避耗尽 → FAILED
        {"FAILED": 1, "VERIFIED": 1},  # 最后一个任务成功，队列清空
    )
    w = SyncCompletionWatcher(hub, counts)

    w.handle({"type": "plan"})
    assert w.handle({"type": "task", "task_id": 1, "state": "RETRY_WAIT"}) is None
    assert w.handle({"type": "task", "task_id": 1, "state": "FAILED"}) is None
    payload = w.handle({"type": "task", "task_id": 2, "state": "VERIFIED"})
    assert payload["failed"] == 1 and payload["has_failures"] is True
    assert payload["verified"] == 1


def test_all_auth_required_drains_and_flags():
    hub = EventHub()
    hub.subscribe()
    counts = Counts({"PENDING": 1}, {"AUTH_REQUIRED": 1})
    w = SyncCompletionWatcher(hub, counts)
    w.handle({"type": "plan"})
    payload = w.handle({"type": "task", "task_id": 1, "state": "AUTH_REQUIRED"})
    assert payload["auth_required"] == 1 and payload["has_failures"] is False


def test_counts_failure_never_publishes_completed():
    """查库失败绝不误发「备份完成」（空计数会被判成归零）。"""
    hub = EventHub()
    hub.subscribe()
    q = hub.subscribe()
    counts = Counts({"PENDING": 1}, RuntimeError("db locked"))
    w = SyncCompletionWatcher(hub, counts)
    w.handle({"type": "plan"})
    assert w.handle({"type": "task", "task_id": 1, "state": "VERIFIED"}) is None
    assert [e for e in _drain(q) if e["type"] == "sync"] == []


def test_restarted_round_takes_latest_plan_as_baseline():
    """上一轮未归零又点「开始备份」：以最后一次 plan 为基线。"""
    hub = EventHub()
    hub.subscribe()
    counts = Counts({"PENDING": 10}, {"PENDING": 20, "VERIFIED": 5}, {"VERIFIED": 25})
    w = SyncCompletionWatcher(hub, counts)
    w.handle({"type": "plan"})  # 第一次开始
    w.handle({"type": "plan"})  # 队列未清空又点了一次
    payload = w.handle({"type": "task", "task_id": 9, "state": "VERIFIED"})
    assert payload["verified"] == 20


def test_unrelated_event_types_are_ignored():
    hub = EventHub()
    counts = Counts({"VERIFIED": 1})
    w = SyncCompletionWatcher(hub, counts)
    assert w.handle({"type": "scan", "state": "COMPLETE"}) is None
    assert w.handle({"type": "scan_progress"}) is None
    assert w.handle({"type": "telegram", "kind": "status_changed"}) is None
    assert counts.calls == 0


def test_worker_thread_survives_handler_exception():
    """判定线程是旁路：单条事件处理异常不杀死线程。"""
    hub = EventHub()
    done = threading.Event()

    class Boom:
        def handle(self, event):  # noqa: ANN001, ANN202
            done.set()
            raise RuntimeError("boom")

    w = SyncCompletionWatcher(hub, Counts({"PENDING": 1}))
    # 直接驱动内部循环体：替换 handle 后启动线程，验证异常被吞且线程存活
    w.handle = Boom().handle  # type: ignore[method-assign]
    w.start()
    try:
        hub.publish("task", {"task_id": 1, "state": "VERIFIED"})
        assert done.wait(timeout=2.0)
    finally:
        w.stop()  # 能在超时内 join 回来 = 线程没死


def test_start_is_idempotent_and_stop_releases_subscription():
    hub = EventHub()
    w = SyncCompletionWatcher(hub, Counts({}))
    w.start()
    first = w._thread
    w.start()  # 幂等
    assert w._thread is first
    assert len(hub._subs) == 1
    w.stop()
    assert w._thread is None and len(hub._subs) == 0
