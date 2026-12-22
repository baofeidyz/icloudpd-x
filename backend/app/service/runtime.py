"""账号运行时与同步暂停控制（service 域共享的纯数据结构）。"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field


@dataclass
class SyncControl:
    paused: bool = False
    # 显式同步是否至少成功启动过一次（KV 持久化，见 SyncingMixin.mark_sync_started）。
    # 语义区分「暂停中」与「从未启动」：保存备份设置会自动暂停，但从未启动过的
    # 部署不应显示「恢复同步」。
    ever_started: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def set_paused(self, value: bool) -> None:
        with self._lock:
            self.paused = value

    def is_paused(self) -> bool:
        with self._lock:
            return self.paused

    def mark_started(self) -> None:
        with self._lock:
            self.ever_started = True


# Setting 表 KV 键（SyncingMixin.mark_sync_started 持久化 / ServiceContainer 启动时恢复）
SYNC_EVER_STARTED_KEY = "sync.ever_started"
# 环形扫描日志 seq（ServiceContainer 启动恢复 / 每条日志追加后持久化）
SCAN_LOG_SEQ_KEY = "scan.log_seq"


@dataclass
class AccountRuntime:
    """一个 Apple 账号的运行时装配：适配器会话、库、存储根、扫描指针。"""

    account_id: int
    account_key: str
    adapter: object | None
    library_external_id: str
    storage_root_id: int
    display_name: str | None = None
    # 备份范围：per-library 扫描指针（external_library_id → {last_scan_run_id, confirmation_run_id}）
    library_runs: dict[str, dict[str, int | None]] = field(default_factory=dict)

    def run_pointers(self, external_library_id: str) -> dict[str, int | None]:
        """取（或初始化）某库的扫描指针。"""
        return self.library_runs.setdefault(
            external_library_id, {"last_scan_run_id": None, "confirmation_run_id": None}
        )

    # 主库兼容别名（api-router-split 单源化）：不再存镜像字段，直接读写
    # primary-library 指针——镜像值与真实指针永不脱节
    @property
    def last_scan_run_id(self) -> int | None:
        return self.run_pointers(self.library_external_id)["last_scan_run_id"]

    @last_scan_run_id.setter
    def last_scan_run_id(self, value: int | None) -> None:
        self.run_pointers(self.library_external_id)["last_scan_run_id"] = value

    @property
    def confirmation_run_id(self) -> int | None:
        return self.run_pointers(self.library_external_id)["confirmation_run_id"]

    @confirmation_run_id.setter
    def confirmation_run_id(self, value: int | None) -> None:
        self.run_pointers(self.library_external_id)["confirmation_run_id"] = value

