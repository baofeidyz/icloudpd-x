"""任务队列单元测试：认领/续租/退避/恢复/幂等入队（T14 部分）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from backend.app.domain.enums import ErrorCode
from backend.app.jobs.backoff import BackoffPolicy
from backend.app.jobs.queue import TaskQueue
from backend.app.persistence.db import _set_sqlite_pragmas
from backend.app.persistence.models import Account, Base, CloudResource, Library, SyncTask


@pytest.fixture()
def session_factory(tmp_path):
    eng = create_engine(f"sqlite+pysqlite:///{tmp_path/'q.db'}")
    event.listen(eng, "connect", _set_sqlite_pragmas)
    Base.metadata.create_all(eng)
    with Session(eng) as s:
        s.add(Account(id=1, opaque_account_key="t"))
        s.add(Library(id=1, account_id=1, external_library_id="l"))
        s.flush()
        for rid in (101, 102, 103):
            s.add(
                CloudResource(
                    id=rid, library_id=1, external_resource_key=f"k{rid}", version_key="v", role="original_image"
                )
            )
        s.commit()
    return sessionmaker(bind=eng, expire_on_commit=False)


def test_enqueue_idempotent(session_factory):
    queue = TaskQueue(session_factory)
    created = queue.enqueue([101, 102])
    assert len(created) == 2
    again = queue.enqueue([101, 102, 103])
    # 返回覆盖全部输入的任务 ID：101/102 复用既有任务，103 新建
    assert len(again) == 3
    assert again[:2] == created
    assert again[2] not in created
    # 重复执行不产生重复活动任务（T14）
    counts = queue.counts_by_state()
    assert counts.get("PENDING") == 3


def test_claim_is_exclusive_and_ordered(session_factory):
    queue = TaskQueue(session_factory)
    queue.enqueue([101, 102, 103])
    claims = [queue.claim_next() for _ in range(3)]
    assert [c[0] for c in claims] == [1, 2, 3]  # 按 ID 升序
    assert len({c[1] for c in claims}) == 3  # 各自独立 token
    assert queue.claim_next() is None  # 队列空

    # 旧 token 不能推进新 token 的任务
    assert queue.mark_verified(1, claims[0][1] + "wrong") is False


def test_lease_renewal_and_expiration(session_factory):
    queue = TaskQueue(session_factory, lease_seconds=600)
    queue.enqueue([101])
    task_id, token = queue.claim_next()
    assert queue.renew_lease(task_id, token) is True
    assert queue.renew_lease(task_id, token + "x") is False

    # 模拟租约过期 → 恢复回收
    with session_factory() as s, s.begin():
        task = s.get(SyncTask, task_id)
        task.lease_until = datetime.now(UTC) - timedelta(seconds=1)
    recovered = queue.recover_expired_leases()
    assert recovered == 1
    with session_factory() as s:
        task = s.get(SyncTask, task_id)
        assert task.state == "PENDING"
        assert task.lease_token is None


def test_retry_backoff_then_failed(session_factory):
    """T07 基础：退避等待；耗尽 → FAILED。"""
    policy = BackoffPolicy(base_seconds=30, max_attempts=3, jitter_ratio=0.0)
    queue = TaskQueue(session_factory, backoff=policy)
    queue.enqueue([101])

    for expected_attempt in (1, 2, 3):
        task_id, token = queue.claim_next()
        assert task_id == 1
        assert queue.mark_retry_wait(task_id, token, ErrorCode.TRANSFER_FAILED, "boom")
        # 模拟时间流逝：跳过退避等待，直接到期
        if expected_attempt < 3:
            with session_factory() as s, s.begin():
                s.get(SyncTask, task_id).next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    # 第 3 次耗尽 → FAILED
    with session_factory() as s:
        task = s.get(SyncTask, task_id)
        assert task.state == "FAILED"
        assert task.last_error_code == "TRANSFER_FAILED"
        assert queue.claim_next() is None  # FAILED 不再被自动认领

    # 手动重试恢复
    assert queue.manual_retry(task_id) is True
    with session_factory() as s:
        assert s.get(SyncTask, task_id).state == "PENDING"


def test_retry_after_overrides_backoff(session_factory):
    policy = BackoffPolicy(base_seconds=30, jitter_ratio=0.0)
    queue = TaskQueue(session_factory, backoff=policy)
    queue.enqueue([101])
    task_id, token = queue.claim_next()
    queue.mark_retry_wait(task_id, token, ErrorCode.RATE_LIMITED, "429", retry_after_seconds=90)
    with session_factory() as s:
        task = s.get(SyncTask, task_id)
        assert task.state == "RETRY_WAIT"
        assert task.last_error_code == "RATE_LIMITED"
        delay = task.next_attempt_at - datetime.now(UTC)
        assert 80 <= delay.total_seconds() <= 95  # Retry-After 优先


def test_auth_required_pauses_task(session_factory):
    queue = TaskQueue(session_factory)
    queue.enqueue([101])
    task_id, token = queue.claim_next()
    assert queue.mark_auth_required(task_id, token, "mfa expired") is True
    assert queue.paused_by_auth() is True
    assert queue.claim_next() is None  # AUTH_REQUIRED 不被认领
    # 认证恢复后手动/自动回 PENDING
    with session_factory() as s, s.begin():
        task = s.get(SyncTask, task_id)
        task.state = "PENDING"
    assert queue.claim_next() is not None


def test_reset_auth_required_unfreezes_queue(session_factory):
    """认证恢复后 reset_auth_required 必须把 AUTH_REQUIRED 任务放回队列，否则 worker 永久暂停。"""
    queue = TaskQueue(session_factory)
    queue.enqueue([101, 102])
    task_id, token = queue.claim_next()
    queue.mark_auth_required(task_id, token, "adapter not authenticated")
    # worker 在 run_once 里先查 paused_by_auth，为 True 时一个任务都不领
    assert queue.paused_by_auth() is True
    # 认证恢复 → 解冻：AUTH_REQUIRED 回 PENDING，计数正确
    assert queue.reset_auth_required() == 1
    assert queue.paused_by_auth() is False
    assert queue.claim_next() is not None
    # 幂等：无 AUTH_REQUIRED 时返回 0
    assert queue.reset_auth_required() == 0


def test_verified_happy_path(session_factory):
    queue = TaskQueue(session_factory)
    queue.enqueue([101])
    task_id, token = queue.claim_next()
    assert queue.mark_verifying(task_id, token) is True
    assert queue.mark_verified(task_id, token) is True
    with session_factory() as s:
        task = s.get(SyncTask, task_id)
        assert task.state == "VERIFIED"
        assert task.attempt_count == 1


def test_double_enqueue_never_duplicates_active_tasks(session_factory):
    """T14：重复入队幂等。"""
    queue = TaskQueue(session_factory)
    queue.enqueue([101, 102, 103])
    queue.enqueue([101, 102, 103])
    queue.enqueue([101, 102, 103])
    counts = queue.counts_by_state()
    assert counts.get("PENDING") == 3
