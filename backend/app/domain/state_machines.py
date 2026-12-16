"""扫描与下载任务状态机（spec §6/§8）。

集中定义合法转移，状态变更必须经由这些谓词校验；
违规转移在领域层抛出 InvalidTransition。
"""

from __future__ import annotations

from .enums import ScanState, SyncTaskState

SCAN_TRANSITIONS: dict[ScanState, frozenset[ScanState]] = {
    ScanState.CREATED: frozenset({ScanState.SCANNING, ScanState.CANCELLED}),
    ScanState.SCANNING: frozenset({ScanState.VALIDATING, ScanState.FAILED, ScanState.CANCELLED}),
    ScanState.VALIDATING: frozenset(
        {ScanState.COMPLETE, ScanState.INCOMPLETE, ScanState.FAILED, ScanState.CANCELLED}
    ),
    # 终态：COMPLETE 不可被后续失败覆盖；INCOMPLETE/FAILED 可重新扫描（新 run）
    ScanState.COMPLETE: frozenset(),
    ScanState.INCOMPLETE: frozenset(),
    ScanState.FAILED: frozenset(),
    ScanState.CANCELLED: frozenset(),
}

TASK_TRANSITIONS: dict[SyncTaskState, frozenset[SyncTaskState]] = {
    SyncTaskState.PENDING: frozenset(
        {SyncTaskState.DOWNLOADING, SyncTaskState.CANCELLED}
    ),
    SyncTaskState.DOWNLOADING: frozenset(
        {
            SyncTaskState.VERIFYING,
            SyncTaskState.RETRY_WAIT,
            SyncTaskState.AUTH_REQUIRED,
            SyncTaskState.PENDING,  # 用户暂停中断：无损退回队列（不消耗尝试次数）
            SyncTaskState.CANCELLED,
        }
    ),
    SyncTaskState.VERIFYING: frozenset(
        {SyncTaskState.VERIFIED, SyncTaskState.RETRY_WAIT, SyncTaskState.CANCELLED}
    ),
    SyncTaskState.VERIFIED: frozenset(
        {SyncTaskState.PENDING}  # missing or corrupt（spec §8 状态图）
    ),
    SyncTaskState.RETRY_WAIT: frozenset(
        {SyncTaskState.PENDING, SyncTaskState.FAILED, SyncTaskState.CANCELLED}
    ),
    SyncTaskState.AUTH_REQUIRED: frozenset(
        {SyncTaskState.PENDING, SyncTaskState.CANCELLED}
    ),
    SyncTaskState.FAILED: frozenset({SyncTaskState.PENDING, SyncTaskState.CANCELLED}),  # manual retry / 范围外取消
    SyncTaskState.CANCELLED: frozenset(),  # 取消保留已完成文件
}


class InvalidTransition(Exception):
    def __init__(self, machine: str, source: str, target: str) -> None:
        super().__init__(f"invalid {machine} transition: {source} -> {target}")
        self.machine = machine
        self.source = source
        self.target = target


def can_transition_scan(source: ScanState, target: ScanState) -> bool:
    return target in SCAN_TRANSITIONS[source]


def transition_scan(source: ScanState, target: ScanState) -> ScanState:
    if not can_transition_scan(source, target):
        raise InvalidTransition("scan", source.value, target.value)
    return target


def can_transition_task(source: SyncTaskState, target: SyncTaskState) -> bool:
    return target in TASK_TRANSITIONS[source]


def transition_task(source: SyncTaskState, target: SyncTaskState) -> SyncTaskState:
    if not can_transition_task(source, target):
        raise InvalidTransition("task", source.value, target.value)
    return target


TERMINAL_TASK_STATES = frozenset({SyncTaskState.VERIFIED, SyncTaskState.FAILED, SyncTaskState.CANCELLED})
ACTIVE_TASK_STATES = frozenset(TASK_TRANSITIONS) - TERMINAL_TASK_STATES
