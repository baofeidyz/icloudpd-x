"""完成度聚合与快照缓存（spec §11 的多账号/多库聚合，api-router-split 下沉）。

api 层（app.py）re-export 这些符号：调用方 `from backend.app.api.app import
CompletionSnapshotCache` 与 `_merge_evaluations` 的既有路径保持可导入。
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from backend.app.service import ServiceContainer

logger = logging.getLogger(__name__)


def _account_run_evaluations(container: ServiceContainer, account_id: int) -> list:
    """账号的运行级评估：选中范围内每个库的最新一次扫描（有运行才评估）。

    备份范围多库语义：账号完成判定 = 各选中库评估的 AND 合并；
    从未扫描的账号 → evaluate(None)（诚实"未开始"）。
    """
    runtime = container.account_runtimes[account_id]
    config = container.get_scope_config(account_id)
    from backend.app.domain.backup_scope import scope_targets

    evaluations = []
    for target in scope_targets(config):
        pointers = runtime.library_runs.get(target.external_library_id)
        if pointers and pointers["last_scan_run_id"] is not None:
            evaluations.append(
                container.evaluator.evaluate(
                    pointers["last_scan_run_id"],
                    confirmation_run_id=pointers["confirmation_run_id"],
                )
            )
    if not evaluations:
        evaluations.append(container.evaluator.evaluate(None))
    return evaluations


def _merge_evaluations(evaluations: list, all_complete_label: str = "全部账号已验证") -> dict:
    """多运行聚合完成判定：分母求和、布尔因子 AND（诚实聚合，绝不取最优）。

    用于多账号聚合与单账号多库聚合（同一套语义）；单运行与旧版逐字段一致。
    """
    if len(evaluations) == 1:
        return evaluations[0].summary()

    def _sum(attr: str) -> int:
        return sum(getattr(e, attr) for e in evaluations)

    factors = {}
    for key in (
        "missing_components", "missing_assets", "missing_resources",
        "unresolved_tasks", "failed_tasks", "waiting_retry",
        "corrupted_resources", "insufficiently_verified_resources",
        "size_match_only_resources", "pending_bytes", "pending_unknown",
    ):
        factors[key] = _sum(key)
    factors["incremental"] = all(e.coverage_ok or e.coverage == "INCREMENTAL" for e in evaluations) and any(
        e.coverage == "INCREMENTAL" for e in evaluations
    )
    factors["coverage_ok"] = all(e.coverage_ok for e in evaluations)
    factors["validation_passed"] = all(e.validation_passed for e in evaluations)
    factors["waiting_auth"] = any(e.waiting_auth for e in evaluations)
    confirms = [e.confirmation_scan_matches for e in evaluations]
    factors["confirmation_scan_matches"] = (
        None if any(c is None for c in confirms) else all(bool(c) for c in confirms)
    )

    all_complete = all(e.complete for e in evaluations)
    incomplete_labels = [e.state_label for e in evaluations if not e.complete]
    return {
        "complete": all_complete,
        "state_label": (
            all_complete_label if all_complete
            else (incomplete_labels[0] if incomplete_labels else "覆盖不确定")
        ),
        "asset_rate": (
            None if _sum("asset_denominator") == 0
            else round(_sum("asset_complete") / _sum("asset_denominator"), 4)
        ),
        "resource_rate": (
            None if _sum("resource_denominator") == 0
            else round(_sum("resource_complete") / _sum("resource_denominator"), 4)
        ),
        "asset_complete": _sum("asset_complete"),
        "resource_complete": _sum("resource_complete"),
        "asset_on_disk": _sum("asset_on_disk"),
        "resource_on_disk": _sum("resource_on_disk"),
        "denominators": {
            "assets": _sum("asset_denominator"),
            "resources": _sum("resource_denominator"),
        },
        "byte_progress": {
            "bytes": _sum("byte_progress_bytes"),
            "expected_bytes": _sum("byte_expected_bytes"),
            "known_resources": _sum("byte_known_resources"),
            "unknown_resources": _sum("byte_unknown_resources"),
        },
        "factors": factors,
        "empty_library": all(e.empty_library for e in evaluations),
        "zero_required_tracked": any(e.zero_required_tracked for e in evaluations),
        "problems": [p for e in evaluations for p in e.problems],
    }


def _account_completion_payload_from(
    container: ServiceContainer, account_id: int, evaluations: list
) -> dict:
    runtime = container.account_runtimes[account_id]
    # 多库全完成标签：范围清单 + 最晚时间点 + 校验等级（诚实范围表述）
    label = "全部账号已验证"
    if len(evaluations) > 1:
        finished = [e.scan_finished_at for e in evaluations if e.scan_finished_at]
        level = getattr(evaluations[0], "min_verify_level", None)
        when = max(finished).isoformat() if finished else None
        parts = ["范围：当前备份范围"]
        if when:
            parts.append(f"时间点：{when}")
        if level:
            parts.append(f"校验等级：{level}")
        label = f"已验证备份（{'；'.join(parts)}）"
    return {
        "account_id": account_id,
        "display_name": runtime.display_name,
        "completion": _merge_evaluations(evaluations, all_complete_label=label),
    }


def _aggregate_from_run_evaluations(
    container: ServiceContainer, run_evals_by_account: dict[int, list]
) -> dict:
    """多账号聚合完成判定：全部 (账号, 选中库) 运行级评估 AND 合并（诚实聚合）。"""
    evaluations: list = []
    labels: list[str] = []
    multi_account = len(run_evals_by_account) > 1
    for run_evals in run_evals_by_account.values():
        evaluations.extend(run_evals)
        if multi_account:
            for e in run_evals:
                if not e.complete:
                    labels.append(e.state_label)
    if not evaluations:
        return container.evaluator.evaluate(None).summary()
    summary = _merge_evaluations(evaluations)
    # 多账号聚合标签：全部完成 → "全部账号已验证"，否则取首个未完成账号的标签
    if multi_account and labels:
        summary["state_label"] = labels[0]
    return summary


class CompletionSnapshotCache:
    """仪表盘完成判定的读缓存（刷新页面 ≠ 扫描，展示数据不必每次重算）。

    - 失效：EventHub 数据版本号（任务终态 / 扫描 / 计划事件）或扫描指针变化时重算；
    - 兜底：max_age 秒内至少重算一次，覆盖未发事件的状态变更（如后台校验、scrub）；
    - 单飞：计算期间持锁，并发的多次刷新只算一次。
    """

    def __init__(self, container: ServiceContainer, max_age: float = 5.0) -> None:
        self._container = container
        self._max_age = max_age
        self._lock = threading.Lock()
        self._key: tuple | None = None
        self._computed_at = 0.0
        self._aggregate: dict = {}
        self._accounts: list[dict] = []

    def _current_key(self) -> tuple:
        c = self._container
        return (
            c.hub.state_version,
            c.last_scan_run_id,
            c.confirmation_run_id,
            tuple(c.account_order),
        )

    def _compute(self) -> tuple[dict, list[dict]]:
        c = self._container
        run_evals_by_account = {aid: _account_run_evaluations(c, aid) for aid in c.account_order}
        accounts = [
            _account_completion_payload_from(c, aid, run_evals_by_account[aid]) for aid in c.account_order
        ]
        return _aggregate_from_run_evaluations(c, run_evals_by_account), accounts

    def get(self) -> tuple[dict, list[dict]]:
        """返回 (聚合完成判定, 逐账号进度)；均为副本，调用方可自由修改。"""
        key = self._current_key()
        with self._lock:
            fresh = (
                self._key == key
                and time.monotonic() - self._computed_at < self._max_age
            )
            if not fresh:
                self._aggregate, self._accounts = self._compute()
                self._key, self._computed_at = key, time.monotonic()
            return copy.deepcopy(self._aggregate), copy.deepcopy(self._accounts)
