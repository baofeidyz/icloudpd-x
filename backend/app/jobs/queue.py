"""持久化下载任务队列（spec §8）。

- SQLite 为权威：任务状态、lease、退避时间全部持久化。
- 认领：事务内 UPDATE + lease_token + 过期时间；旧 worker 不能覆盖新 worker 结果。
- 重启恢复：回收过期 lease；崩溃的 DOWNLOADING/VERIFYING 任务回到 PENDING。
- 幂等入队：同一资源仅一个活动任务（数据库部分唯一索引兜底）。
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from backend.app.domain.enums import ErrorCode, SyncTaskState
from backend.app.domain.state_machines import transition_task
from backend.app.jobs.backoff import BackoffPolicy
from backend.app.lifecycle import stopping
from backend.app.persistence.models import CloudResource, Library, SyncTask, TaskAttempt

logger = logging.getLogger(__name__)

DEFAULT_LEASE_SECONDS = 600


class TaskQueue:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        backoff: BackoffPolicy | None = None,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        hub: Any | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.backoff = backoff or BackoffPolicy()
        self.lease_seconds = lease_seconds
        self.hub = hub  # EventHub；None = 不发布

    def _publish_task(self, task_id: int, state: str, error_code: str | None = None) -> None:
        if self.hub is not None:
            self.hub.publish("task", {"task_id": task_id, "state": state, "error_code": error_code})

    # ---------- 入队 ----------

    def enqueue(self, resource_ids: list[int]) -> list[int]:
        """幂等入队。返回与输入等长的任务 ID 列表：
        已有活动任务的资源返回既有任务 ID，否则新建。"""
        task_ids: list[int] = []
        if stopping.is_set():
            return []
        with self.session_factory() as session, session.begin():
            for rid in resource_ids:
                if stopping.is_set():
                    session.rollback()
                    return []
                active = session.scalars(
                    select(SyncTask.id).where(
                        SyncTask.resource_id == rid,
                        SyncTask.state.in_(
                            [
                                SyncTaskState.PENDING.value,
                                SyncTaskState.DOWNLOADING.value,
                                SyncTaskState.VERIFYING.value,
                                SyncTaskState.RETRY_WAIT.value,
                                SyncTaskState.AUTH_REQUIRED.value,
                            ]
                        ),
                    )
                ).first()
                if active is not None:
                    task_ids.append(active)
                    continue
                task = SyncTask(resource_id=rid, state=SyncTaskState.PENDING.value)
                session.add(task)
                session.flush()
                task_ids.append(task.id)
        return task_ids

    # ---------- 认领与续租 ----------

    def claim_next(self) -> tuple[int, str] | None:
        """事务认领一个到期任务。返回 (task_id, lease_token) 或 None。

        候选 = 到期 PENDING + 到期 RETRY_WAIT（退避结束即视为 PENDING，
        与状态机 RETRY_WAIT -> PENDING -> DOWNLOADING 语义一致，单事务原子完成）。
        多账号隔离（审计主题 B2）：认证冻结账号（存在 AUTH_REQUIRED 任务）的
        任务不参与认领——一个账号掉线绝不冻结其他账号的下载。
        """
        now = datetime.now(UTC)
        if stopping.is_set():
            return None
        lease_token = uuid.uuid4().hex
        due = (SyncTask.next_attempt_at.is_(None)) | (SyncTask.next_attempt_at <= now)
        states = [SyncTaskState.PENDING.value, SyncTaskState.RETRY_WAIT.value]
        with self.session_factory() as session, session.begin():
            candidate = session.scalars(
                select(SyncTask.id)
                .where(
                    SyncTask.state.in_(states),
                    due,
                    ~SyncTask.resource_id.in_(self._auth_paused_resource_ids()),
                )
                .order_by(SyncTask.id)
                .limit(1)
            ).first()
            if candidate is None or stopping.is_set():
                return None
            # 事务内 UPDATE 保证原子认领（SQLite 单写者 + 行级条件）
            result = session.execute(
                update(SyncTask)
                .where(
                    SyncTask.id == candidate,
                    SyncTask.state.in_(states),
                    due,
                )
                .values(
                    state=SyncTaskState.DOWNLOADING.value,
                    lease_token=lease_token,
                    lease_until=now + timedelta(seconds=self.lease_seconds),
                    attempt_count=SyncTask.attempt_count + 1,
                )
            )
            if result.rowcount != 1:  # pragma: no cover —— 单进程下不发生，防御性
                return None
            return candidate, lease_token

    @staticmethod
    def _auth_paused_resource_ids():
        """认证冻结账号的资源 ID 子查询（服务端求值，无绑定参数展开）。"""
        auth_accounts = (
            select(Library.account_id)
            .join(CloudResource, CloudResource.library_id == Library.id)
            .join(SyncTask, SyncTask.resource_id == CloudResource.id)
            .where(SyncTask.state == SyncTaskState.AUTH_REQUIRED.value)
        )
        return (
            select(CloudResource.id)
            .join(Library, Library.id == CloudResource.library_id)
            .where(Library.account_id.in_(auth_accounts))
        )

    def paused_account_ids(self) -> set[int]:
        """存在 AUTH_REQUIRED 任务的账号集合（多账号诊断/UI 用）。"""
        with self.session_factory() as session, session.begin():
            rows = session.execute(
                select(Library.account_id)
                .join(CloudResource, CloudResource.library_id == Library.id)
                .join(SyncTask, SyncTask.resource_id == CloudResource.id)
                .where(SyncTask.state == SyncTaskState.AUTH_REQUIRED.value)
                .distinct()
            ).all()
        return {aid for (aid,) in rows}

    def auth_paused_waiting(self) -> bool:
        """是否存在因认证冻结而无法认领的【到期】任务。

        用于 worker 区分「认证阻塞（等待用户）」与「队列空闲」：前者返回
        paused_auth 语义（循环 1s 等待），后者才真正无事可做。
        """
        now = datetime.now(UTC)
        due = (SyncTask.next_attempt_at.is_(None)) | (SyncTask.next_attempt_at <= now)
        with self.session_factory() as session, session.begin():
            return (
                session.scalars(
                    select(SyncTask.id)
                    .where(
                        SyncTask.state.in_(
                            [SyncTaskState.PENDING.value, SyncTaskState.RETRY_WAIT.value]
                        ),
                        due,
                        SyncTask.resource_id.in_(self._auth_paused_resource_ids()),
                    )
                    .limit(1)
                ).first()
                is not None
            )

    def renew_lease(
        self, task_id: int, lease_token: str, bytes_downloaded: int | None = None
    ) -> bool:
        """worker 定期续租；token 不匹配（旧 worker）拒绝。

        bytes_downloaded 非空时顺带持久化下载进度（心跳即进度上报点，
        避免 /api/v1/status 读到恒 0 的陈旧值）。
        """
        with self.session_factory() as session, session.begin():
            values: dict[str, Any] = {
                "lease_until": datetime.now(UTC) + timedelta(seconds=self.lease_seconds),
            }
            if bytes_downloaded is not None:
                values["bytes_downloaded"] = int(bytes_downloaded)
            result = session.execute(
                update(SyncTask)
                .where(
                    SyncTask.id == task_id,
                    SyncTask.lease_token == lease_token,
                    SyncTask.state.in_(
                        [SyncTaskState.DOWNLOADING.value, SyncTaskState.VERIFYING.value]
                    ),
                )
                .values(**values)
            )
            return result.rowcount == 1

    # ---------- 状态推进（worker 侧） ----------

    def mark_verifying(
        self, task_id: int, lease_token: str, bytes_downloaded: int | None = None
    ) -> bool:
        with self.session_factory() as session, session.begin():
            task = session.get(SyncTask, task_id)
            if task is None or task.lease_token != lease_token:
                return False
            task.state = transition_task(
                SyncTaskState(task.state), SyncTaskState.VERIFYING
            ).value
            if bytes_downloaded is not None:
                task.bytes_downloaded = int(bytes_downloaded)
        return True

    def mark_verified(self, task_id: int, lease_token: str) -> bool:
        ok = self._advance_with_lease(task_id, lease_token, SyncTaskState.VERIFIED)
        if ok:
            self._publish_task(task_id, "VERIFIED")
            self._end_attempt(task_id, "COMPLETED")
        return ok

    def mark_retry_wait(
        self,
        task_id: int,
        lease_token: str,
        error_code: ErrorCode,
        error_message: str | None,
        retry_after_seconds: int | None = None,
    ) -> bool:
        """失败 → RETRY_WAIT；超过最大尝试次数 → FAILED（绝不当成功）。"""
        with self.session_factory() as session, session.begin():
            task = session.get(SyncTask, task_id)
            if task is None or task.lease_token != lease_token:
                return False  # 旧 worker 不得覆盖新 worker 状态
            current = SyncTaskState(task.state)
            attempt_no = task.attempt_count
            if current in (SyncTaskState.DOWNLOADING, SyncTaskState.VERIFYING):
                if self.backoff.should_retry(attempt_no):
                    task.state = transition_task(current, SyncTaskState.RETRY_WAIT).value
                    target = SyncTaskState.RETRY_WAIT
                else:
                    # 耗尽：DOWNLOADING -> RETRY_WAIT -> FAILED（两段合法转移）
                    task.state = transition_task(current, SyncTaskState.RETRY_WAIT).value
                    task.state = transition_task(SyncTaskState.RETRY_WAIT, SyncTaskState.FAILED).value
                    target = SyncTaskState.FAILED
            else:
                target = current
            task.lease_token = None
            task.lease_until = None
            task.last_error_code = error_code.value
            task.last_error_message = error_message
            if target is SyncTaskState.RETRY_WAIT:
                task.next_attempt_at = datetime.now(UTC) + self.backoff.next_delay(
                    attempt_no, retry_after_seconds
                )
            else:
                task.next_attempt_at = None
        self._publish_task(task_id, target.value, error_code.value)
        self._end_attempt(task_id, "FAILED", error_code)
        return True

    def mark_auth_required(self, task_id: int, lease_token: str, error_message: str) -> bool:
        """认证问题 → AUTH_REQUIRED：暂停队列等待用户处理，不循环轰炸。"""
        with self.session_factory() as session, session.begin():
            task = session.get(SyncTask, task_id)
            if task is None or task.lease_token != lease_token:
                return False
            task.state = transition_task(SyncTaskState(task.state), SyncTaskState.AUTH_REQUIRED).value
            task.lease_token = None
            task.lease_until = None
            task.last_error_code = ErrorCode.AUTH_REQUIRED.value
            task.last_error_message = error_message
        self._publish_task(task_id, SyncTaskState.AUTH_REQUIRED.value, ErrorCode.AUTH_REQUIRED.value)
        self._end_attempt(task_id, "FAILED", ErrorCode.AUTH_REQUIRED)
        return True

    def mark_cancelled(
        self, task_id: int, lease_token: str, error_code: ErrorCode, error_message: str
    ) -> bool:
        """目标已被取代且租约仍属本 worker → CANCELLED：不重试，也不计为失败。"""
        with self.session_factory() as session, session.begin():
            task = session.get(SyncTask, task_id)
            if task is None or task.lease_token != lease_token:
                return False
            current = SyncTaskState(task.state)
            if current in (SyncTaskState.DOWNLOADING, SyncTaskState.VERIFYING):
                task.state = transition_task(current, SyncTaskState.CANCELLED).value
            elif current is not SyncTaskState.CANCELLED:
                return False
            task.lease_token = None
            task.lease_until = None
            task.next_attempt_at = None
            task.last_error_code = error_code.value
            task.last_error_message = error_message
        self._publish_task(task_id, SyncTaskState.CANCELLED.value, error_code.value)
        self._end_attempt(task_id, "CANCELLED", error_code)
        return True

    def manual_retry(self, task_id: int) -> bool:
        """手动重试：FAILED/VERIFIED(missing/corrupt)/CANCELLED → PENDING。"""
        with self.session_factory() as session, session.begin():
            task = session.get(SyncTask, task_id)
            if task is None:
                return False
            current = SyncTaskState(task.state)
            if current is SyncTaskState.PENDING:
                return True
            if current not in (SyncTaskState.FAILED, SyncTaskState.VERIFIED, SyncTaskState.CANCELLED):
                return False
            task.state = transition_task(current, SyncTaskState.PENDING).value
            task.next_attempt_at = None
            task.attempt_count = 0  # 手动重试重置自动尝试计数
        return True

    def retry_all_failed(self) -> int:
        with self.session_factory() as session, session.begin():
            result = session.execute(
                update(SyncTask)
                .where(
                    SyncTask.state.in_(
                        [SyncTaskState.FAILED.value, SyncTaskState.CANCELLED.value]
                    ),
                )
                .values(
                    state=SyncTaskState.PENDING.value,
                    next_attempt_at=None,
                    attempt_count=0,
                )
            )
            return result.rowcount or 0

    def release_to_pending(self, task_id: int, lease_token: str) -> bool:
        """暂停中断：进行中的任务无损退回队列（不消耗重试次数，不计失败）。

        恢复同步后 worker 立即可再次认领；URL 若在暂停期间过期，
        下载时的刷新路径会自动处理。
        """
        with self.session_factory() as session, session.begin():
            task = session.get(SyncTask, task_id)
            if task is None or task.lease_token != lease_token:
                return False  # 旧 worker 不得覆盖新 worker 状态
            if SyncTaskState(task.state) != SyncTaskState.DOWNLOADING:
                return False
            task.state = SyncTaskState.PENDING.value
            task.bytes_downloaded = 0
            task.lease_token = task.lease_until = None
            task.attempt_count = max(0, task.attempt_count - 1)
            task.next_attempt_at = None
            return True

    def reset_auth_required(self) -> int:
        """认证恢复后调用：AUTH_REQUIRED → PENDING，解冻整个队列。

        设计意图（见 worker.paused_by_auth）：任一任务 AUTH_REQUIRED 即暂停领取，
        等待用户在 WebUI 重新认证；认证恢复后必须把这些任务放回队列，
        否则一次会话失效就会永久冻结所有下载（僵尸任务）。
        """
        with self.session_factory() as session, session.begin():
            result = session.execute(
                update(SyncTask)
                .where(SyncTask.state == SyncTaskState.AUTH_REQUIRED.value)
                .values(
                    state=SyncTaskState.PENDING.value,
                    next_attempt_at=None,
                    attempt_count=0,
                )
            )
            return result.rowcount or 0

    # ---------- 恢复 ----------

    def recover_expired_leases(self) -> int:
        """重启/定期调用：过期 lease（含崩溃残留的空 token）回收至 PENDING。"""
        now = datetime.now(UTC)
        with self.session_factory() as session, session.begin():
            result = session.execute(
                update(SyncTask)
                .where(
                    SyncTask.state.in_(
                        [SyncTaskState.DOWNLOADING.value, SyncTaskState.VERIFYING.value]
                    ),
                    (SyncTask.lease_until.is_(None)) | (SyncTask.lease_until <= now),
                )
                .values(
                    state=SyncTaskState.PENDING.value,
                    lease_token=None,
                    lease_until=None,
                )
            )
            recovered = result.rowcount or 0
        if recovered:
            logger.info("recovered %d expired-lease tasks", recovered)
        return recovered

    # ---------- 查询 ----------

    def counts_by_state(self) -> dict[str, int]:
        with self.session_factory() as session, session.begin():
            rows = session.execute(
                select(SyncTask.state, func_count()).group_by(SyncTask.state)
            ).all()
            return {state: count for state, count in rows}

    def paused_by_auth(self) -> bool:
        with self.session_factory() as session, session.begin():
            return (
                session.scalars(
                    select(SyncTask.id).where(
                        SyncTask.state == SyncTaskState.AUTH_REQUIRED.value
                    ).limit(1)
                ).first()
                is not None
            )

    # ---------- 内部 ----------

    def _advance_with_lease(self, task_id: int, lease_token: str, target: SyncTaskState) -> bool:
        with self.session_factory() as session, session.begin():
            task = session.get(SyncTask, task_id)
            if task is None or task.lease_token != lease_token:
                return False
            task.state = transition_task(SyncTaskState(task.state), target).value
            if target in (SyncTaskState.VERIFIED,):
                task.lease_token = None
                task.lease_until = None
                task.next_attempt_at = None
        return True

    def _end_attempt(self, task_id: int, outcome: str, error_code: Any | None = None) -> None:
        with self.session_factory() as session, session.begin():
            task = session.get(SyncTask, task_id)
            if task is None:
                return
            attempt_no = task.attempt_count
            existing = session.scalars(
                select(TaskAttempt.id).where(
                    TaskAttempt.task_id == task_id, TaskAttempt.attempt_no == attempt_no
                )
            ).first()
            if existing is None:
                session.add(
                    TaskAttempt(
                        task_id=task_id,
                        attempt_no=attempt_no,
                        ended_at=datetime.now(UTC),
                        outcome=outcome,
                        error_code=error_code.value if error_code else None,
                    )
                )


def func_count():
    from sqlalchemy import func

    return func.count()
