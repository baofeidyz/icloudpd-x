"""调度设置生效测试（change: security-contract-fixes #1）：

写设置 → 断言调度器行为/确认扫描延迟真实变化（此前 Setting 表写入全项目无人读取）。
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from backend.app.scheduler.scheduler import BackupScheduler, read_scheduler_settings


@pytest.fixture()
def settings_store() -> dict:
    return {}


def _source(settings_store: dict):
    def _read(_container) -> dict:
        return {
            "confirmation_scan_interval_minutes": settings_store.get(
                "confirmation_scan_interval_minutes", 15
            ),
        }

    return _read


def test_apply_settings_updates_attributes_without_start(settings_store) -> None:
    """未 start 时只更新属性：确认扫描延迟。"""
    settings_store.update(
        confirmation_scan_interval_minutes=60,
    )
    sched = BackupScheduler(MagicMock(), settings_source=_source(settings_store))
    sched.apply_settings()
    assert sched.confirmation_delay_minutes == 60


def test_confirmation_delay_change_alters_trigger_window(settings_store) -> None:
    """确认扫描延迟生效：间隔从 15 → 60 分钟后，10 分钟前完成的扫描不再立即触发。"""
    from datetime import UTC, datetime, timedelta

    settings_store["confirmation_scan_interval_minutes"] = 60
    container = MagicMock()
    runtime = MagicMock()
    runtime.library_runs = {"lib": {"last_scan_run_id": 1, "confirmation_run_id": None}}
    container.account_order = [1]
    container.account_runtimes = {1: runtime}
    ev = MagicMock()
    ev.coverage_ok = True
    ev.unresolved_tasks = 0
    ev.waiting_retry = 0
    ev.scan_finished_at = datetime.now(UTC) - timedelta(minutes=20)
    container.evaluator.evaluate.return_value = ev

    sched = BackupScheduler(container, settings_source=_source(settings_store))
    sched.apply_settings()
    sched._maybe_confirmation_scan()
    container.start_scan.assert_not_called()  # 60 分钟未到，不触发

    # 间隔回 15 分钟：同一状态（20 分钟前完成）→ 触发确认扫描
    settings_store["confirmation_scan_interval_minutes"] = 15
    sched.apply_settings()
    sched._maybe_confirmation_scan()
    container.start_scan.assert_called_once()


# ---------- read_scheduler_settings（真实 Setting 表） ----------

def test_read_scheduler_settings_from_db(tmp_path) -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from backend.app.persistence.models import Base, Setting

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path/'sched.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    container = MagicMock()
    container.session_factory = factory
    with factory() as session, session.begin():
        session.add(Setting(key="daily_scan_enabled", value=json.dumps(False)))
        session.add(Setting(key="scrub_interval_days", value=json.dumps(7)))
        session.add(Setting(key="confirmation_scan_interval_minutes", value=json.dumps(45)))
        session.add(Setting(key="download_workers", value=json.dumps(2)))  # 非调度键，忽略

    settings = read_scheduler_settings(container)
    assert settings == {
        "confirmation_scan_interval_minutes": 45,
    }


def test_read_scheduler_settings_falls_back_on_defaults(tmp_path) -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from backend.app.persistence.models import Base

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path/'sched2.db'}")
    Base.metadata.create_all(engine)
    container = MagicMock()
    container.session_factory = sessionmaker(bind=engine)
    assert read_scheduler_settings(container) == {
        "confirmation_scan_interval_minutes": 15,
    }
