"""重试退避策略（spec §8）。

- 指数退避 + 抖动：base 30s，上限 1h，默认最多 8 次自动尝试。
- 服务端 Retry-After 可覆盖本地计算（且允许更长）。
- 耗尽重试 → FAILED，绝不当作成功。
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta


@dataclass(frozen=True, slots=True)
class BackoffPolicy:
    base_seconds: int = 30
    max_seconds: int = 3600
    max_attempts: int = 8
    jitter_ratio: float = 0.2

    def next_delay(self, attempt_count: int, retry_after_seconds: int | None = None) -> timedelta:
        """attempt_count 为已尝试次数（本次失败后调用）。"""
        if retry_after_seconds is not None and retry_after_seconds > 0:
            return timedelta(seconds=retry_after_seconds)
        delay = self.base_seconds * (2 ** max(0, attempt_count - 1))
        delay = min(delay, self.max_seconds)
        jitter = delay * self.jitter_ratio * (random.random() * 2 - 1)
        return timedelta(seconds=max(1, int(delay + jitter)))

    def should_retry(self, attempt_count: int) -> bool:
        """attempt_count 为已尝试次数；超过上限进入 FAILED。"""
        return attempt_count < self.max_attempts


def utcnow() -> datetime:
    return datetime.now(UTC)
