"""结构守护测试（service-completion-refactor）：

- completion.py 纯判定模块零框架依赖（import 集合断言）
- 纯判定函数无数据库可判定（手工构造 CompletionInputs）
- service 包按域分模块 + facade 公开名兼容
- 目录时间换算显式时区（跨时区部署结果确定）
"""

from __future__ import annotations

import ast
import importlib
from datetime import UTC, datetime
from pathlib import Path

from backend.app.domain.completion import (
    CompletionEvaluation,
    CompletionInputs,
    evaluate_completion,
)
from backend.app.domain.enums import VerifyLevel


def _import_lines(module_path: Path) -> list[str]:
    tree = ast.parse(module_path.read_text())
    modules = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    return modules


def test_completion_module_has_zero_framework_imports():
    """纯判定模块不得 import SQLAlchemy / ORM models / 持久化层。"""
    mod_path = Path(importlib.import_module("backend.app.domain.completion").__file__)
    modules = _import_lines(mod_path)
    forbidden = [m for m in modules if m.startswith(("sqlalchemy", "backend.app.persistence"))]
    assert forbidden == [], f"纯判定模块出现框架依赖: {forbidden}"
    # 允许的依赖仅限标准库 + domain 层
    assert all(
        m == "backend.app.domain.enums" or not m.startswith("backend.app.")
        for m in modules
    ), modules


def _inputs(**overrides) -> CompletionInputs:
    """最小可判定输入：单必需资源、已验证、扫描+确认均 COMPLETE。"""
    base = dict(
        scan_found=True,
        scan_state="COMPLETE",
        coverage_state="COMPLETE_OBSERVED",
        terminal_observed=True,
        scan_error_code=None,
        observed_unique_count=1,
        scan_finished_at=datetime(2025, 6, 1, tzinfo=UTC),
        manifest_digest="D1",
        confirmation_matches=True,
        sar_rows=[(1, 11, True)],
        asset_rows=[(1, "a1", None)],
        role_rows=[(11, "original_image")],
        local_rows=[(11, "TRANSFER_VERIFIED", "ACTIVE")],
        expected_sizes={11: 100},
        local_bytes={11: 100},
        task_state_counts=[],
    )
    base.update(overrides)
    return CompletionInputs(**base)


def test_pure_evaluation_completes_without_database():
    """无 DB：纯输入 → 已验证备份判定。"""
    ev = evaluate_completion(_inputs(), scan_run_id=7, min_level=VerifyLevel.TRANSFER_VERIFIED)
    assert isinstance(ev, CompletionEvaluation)
    assert ev.complete is True
    assert ev.resource_denominator == 1
    assert ev.state_label.startswith("已验证备份")


def test_pure_evaluation_waiting_retry_label():
    """全部未完成任务均为退避等待 → 等待重试（波次1修复语义在纯层保持）。"""
    ev = evaluate_completion(
        _inputs(task_state_counts=[("RETRY_WAIT", 2)]),
        scan_run_id=7, min_level=VerifyLevel.TRANSFER_VERIFIED,
    )
    assert ev.state_label == "等待重试"
    assert ev.complete is False


def test_pure_evaluation_missing_run_records_problem():
    ev = evaluate_completion(_inputs(scan_found=False), scan_run_id=7, min_level=VerifyLevel.TRANSFER_VERIFIED)
    assert ev.state_label == "覆盖不确定"
    assert "scan run not found" in ev.problems


def test_service_package_domains_and_facade():
    """service 包按域分模块；facade 公开名与既有调用方兼容。"""
    pkg_dir = Path(importlib.import_module("backend.app.service").__file__).parent
    for name in ("core.py", "runtime.py", "accounts.py", "adapters.py",
                 "scanning.py", "syncing.py", "pacing.py"):
        assert (pkg_dir / name).is_file(), f"缺少域模块 {name}"
    import backend.app.service as svc

    for name in (
        "ServiceContainer", "SyncControl", "AccountRuntime",
        "UnavailableAdapter", "build_default_adapter", "_default_fake_adapter",
        "_scan_log_message",
    ):
        assert hasattr(svc, name), f"facade 缺少公开名 {name}"
    # 既有公开签名：evaluator 与容器方法
    import inspect

    from backend.app.domain.completion_evaluator import CompletionEvaluator

    sig = inspect.signature(CompletionEvaluator.evaluate)
    assert list(sig.parameters) == ["self", "scan_run_id", "confirmation_run_id"]
    for method in (
        "bootstrap_accounts", "add_account", "resolve_download_target",
        "start_scan", "start_sync", "start_workers", "recover",
        "trigger_scrub_background", "download_pacing", "get_scope_config", "set_layout_config",
        "scan_logs", "adapter_ready",
    ):
        assert callable(getattr(svc.ServiceContainer, method)), method


def test_dir_prefix_uses_explicit_timezone():
    """目录时间换算显式时区：同一时刻在不同 tz 下产生确定的年/月。"""
    from backend.app.domain.storage_layout import date_relative_prefix

    instant = datetime(2025, 6, 7, 23, 30, tzinfo=UTC)
    assert date_relative_prefix(instant, tz=UTC) == "2025/06"
    # 东九区已是 6 月 8 日 → 2025/06；西十一区仍是 6 月 7 日 → 2025/06
    from datetime import timedelta
    from datetime import timezone as _tz

    tokyo = _tz(timedelta(hours=9))
    hawaii = _tz(-timedelta(hours=10))
    assert date_relative_prefix(instant, tz=tokyo) == "2025/06"
    assert date_relative_prefix(instant, tz=hawaii) == "2025/06"
    # 跨月边界才见真章：UTC 7 月 1 日 00:30 在西十区仍是 6 月 30 日
    edge = datetime(2025, 7, 1, 0, 30, tzinfo=UTC)
    assert date_relative_prefix(edge, tz=UTC) == "2025/07"
    assert date_relative_prefix(edge, tz=_tz(-timedelta(hours=10))) == "2025/06"
    assert date_relative_prefix(None, tz=UTC) == ""
