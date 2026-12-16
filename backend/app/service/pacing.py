"""下载节流画像域：批次进度/批间休息状态与下载画像（WebUI 进度面板数据源）。"""

from __future__ import annotations

import time


class PacingMixin:
    """下载画像：批次节流状态聚合 + 活动/最近完成下载快照透传。"""

    def active_downloads(self) -> list[dict]:
        """正在下载的任务画像（文件名/已写字节/总字节），供 WebUI 实时进度。"""
        getter = getattr(self.downloader, "snapshot_active_downloads", None)
        return getter() if callable(getter) else []

    def recent_downloads(self) -> list[dict]:
        """最近完成的下载（最多 8 条），供 WebUI 进度面板「已完成」区。"""
        getter = getattr(self.downloader, "snapshot_recent_completed", None)
        return getter() if callable(getter) else []

    def download_pacing(self) -> dict | None:
        """批次节流画像：本批进度/上限 + 是否在批间休息（WebUI 展示）。"""
        with self._pacing_lock:
            states = [dict(s) for s in self._pacing_states]
        if not states:
            return None
        now = time.time()
        processed = min(sum(s["processed"] for s in states), sum(s["limit"] for s in states))
        limit = sum(s["limit"] for s in states)
        pauses = [s["pause_until"] for s in states if s["pause_until"]]
        pause_remaining = round(max(0.0, max(pauses) - now), 1) if pauses else None
        return {
            "workers": len(states),
            "processed": processed,
            "limit": limit,
            "pause_remaining": pause_remaining,
        }
