"""下载 worker 循环：认领 → 执行 → 恢复。

- SIGTERM：停止领新任务，当前任务按块取消，残留租约启动时回收（安全收尾）。
- 认证失效按账号隔离：仅冻结失效账号的任务认领（多账号下其他账号照常），
  全部到期任务都被冻结时返回 paused_auth 等待用户在 WebUI 重新认证。
- 定期回收过期 lease。
"""

from __future__ import annotations

import logging
import threading

from sqlalchemy.orm import Session, sessionmaker

from backend.app.downloads.downloader import ResourceDownloader
from backend.app.jobs.queue import TaskQueue
from backend.app.lifecycle import stopping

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
        """单步：处理一个任务。返回状态摘要或 None（无事可做）。

        多账号隔离（审计主题 B2）：认证冻结发生在认领侧（claim_next 排除
        冻结账号的任务），worker 不再做全局判定——账号 A 掉线时账号 B 的
        任务照常认领执行。仅当【所有】到期任务都因认证被阻塞时才返回
        paused_auth（等待认证恢复），与队列空闲（None）可区分。
        """
        if stopping.is_set():
            return None
        self._iterations += 1
        if self._iterations % self.lease_recover_every == 0:
            self.queue.recover_expired_leases()

        claimed = self.queue.claim_next()
        if claimed is None:
            return "paused_auth" if self.queue.auth_paused_waiting() else None
        task_id, lease_token = claimed
        if stopping.is_set():
            self.queue.release_to_pending(task_id, lease_token)
            return None
        logger.info("worker executing task %s", task_id)
        try:
            result = self.downloader.execute(task_id, lease_token)
        except Exception:  # noqa: BLE001 —— 异常穿透会让 lease 挂死到过期回收，
            # 任务困在 DOWNLOADING 反复崩（审计 C3 教训）；兜底转重试路径
            if stopping.is_set():
                self.queue.release_to_pending(task_id, lease_token)
                return None
            logger.exception("task %s crashed unexpectedly", task_id)
            try:
                from backend.app.domain.enums import ErrorCode
                self.queue.mark_retry_wait(task_id, lease_token, ErrorCode.UNKNOWN, "unexpected internal error", None)
            except Exception:  # noqa: BLE001
                logger.exception("task %s fallback retry marking failed", task_id)
            return "RETRY_WAIT"
        return result.final_state

    def request_stop(self) -> None:
        """SIGTERM 处理：不再领取新任务；进行中的任务由下载器响应停机事件。"""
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
