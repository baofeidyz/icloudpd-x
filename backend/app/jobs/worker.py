"""下载 worker 循环：认领 → 执行 → 恢复。

- SIGTERM：停止领新任务，当前任务由 lease 过期机制自然恢复（安全收尾）。
- AUTH_REQUIRED 出现即暂停领新任务，等待用户在 WebUI 重新认证。
- 定期回收过期 lease。
"""

from __future__ import annotations

import logging
import threading

from sqlalchemy.orm import Session, sessionmaker

from backend.app.downloads.downloader import ResourceDownloader
from backend.app.jobs.queue import TaskQueue

logger = logging.getLogger(__name__)


class DownloadWorker:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        queue: TaskQueue,
        downloader: ResourceDownloader,
        lease_recover_every: int = 10,
    ) -> None:
        self.session_factory = session_factory
        self.queue = queue
        self.downloader = downloader
        self.lease_recover_every = lease_recover_every
        self.stop_event = threading.Event()
        self._iterations = 0

    def run_once(self) -> str | None:
        """单步：处理一个任务。返回状态摘要或 None（无事可做）。"""
        self._iterations += 1
        if self._iterations % self.lease_recover_every == 0:
            self.queue.recover_expired_leases()

        if self.queue.paused_by_auth():
            return "paused_auth"

        claimed = self.queue.claim_next()
        if claimed is None:
            return None
        task_id, lease_token = claimed
        logger.info("worker executing task %s", task_id)
        try:
            result = self.downloader.execute(task_id, lease_token)
        except Exception:  # noqa: BLE001 —— 异常穿透会让 lease 挂死到过期回收，
            # 任务困在 DOWNLOADING 反复崩（审计 C3 教训）；兜底转重试路径
            logger.exception("task %s crashed unexpectedly", task_id)
            try:
                from backend.app.domain.enums import ErrorCode
                self.queue.mark_retry_wait(task_id, lease_token, ErrorCode.UNKNOWN, "unexpected internal error", None)
            except Exception:  # noqa: BLE001
                logger.exception("task %s fallback retry marking failed", task_id)
            return "RETRY_WAIT"
        return result.final_state

    def request_stop(self) -> None:
        """SIGTERM 处理：不再领取新任务；进行中的任务留给 lease 过期回收。"""
        self.stop_event.set()

    def drain(self, max_steps: int = 10000) -> dict[str, int]:
        """批量处理直至队列空（测试/CLI 用）。"""
        summary: dict[str, int] = {}
        for _ in range(max_steps):
            if self.stop_event.is_set():
                break
            state = self.run_once()
            if state is None or state == "paused_auth":
                break
            summary[state] = summary.get(state, 0) + 1
        return summary
