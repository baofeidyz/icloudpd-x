"""完成判定读缓存：刷新页面 ≠ 扫描——数据未变不重算，事件到达或兜底过期后才重算。"""

from __future__ import annotations

import time

import pytest

from backend.app.adapters.fake.adapter import FakeAdapter, FakeAssetSpec, FakeResourceSpec
from backend.app.api.app import CompletionSnapshotCache
from backend.app.service import ServiceContainer


@pytest.fixture()
def container(tmp_path):
    photos = tmp_path / "photos"
    photos.mkdir()
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'cache.db'}",
        adapter=FakeAdapter(
            [
                FakeAssetSpec(
                    asset_id=f"a{i}",
                    resources=[FakeResourceSpec(key=f"r{i}", version="v1", size=512)],
                )
                for i in range(3)
            ],
        ),
        storage_root_path=str(photos),
    )
    container.bootstrap_account()
    return container


@pytest.fixture()
def evaluate_calls(container, monkeypatch):
    calls: list = []
    original = container.evaluator.evaluate

    def counting(*args, **kwargs):
        calls.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(container.evaluator, "evaluate", counting)
    return calls


def test_snapshot_reused_until_data_changes(container, evaluate_calls):
    cache = CompletionSnapshotCache(container)
    first, accounts = cache.get()
    computed = len(evaluate_calls)
    assert computed > 0 and accounts

    # 数据未变：重复读取（每次刷新页面）不再触发评估
    assert cache.get() == (first, accounts)
    assert len(evaluate_calls) == computed

    # 返回值是副本：调用方修改不会污染缓存
    first["state_label"] = "tampered"
    assert cache.get()[0]["state_label"] != "tampered"

    # 任务终态事件 → 失效重算
    container.hub.publish("task", {"task_id": 1, "state": "VERIFIED", "error_code": None})
    cache.get()
    assert len(evaluate_calls) > computed

    # scan_progress 只是逐页日志，不代表完成判定数据变化 → 不失效
    before = len(evaluate_calls)
    container.hub.publish("scan_progress", {"page": 1})
    cache.get()
    assert len(evaluate_calls) == before


def test_snapshot_respects_max_age_bound(container, evaluate_calls, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    cache = CompletionSnapshotCache(container, max_age=0.0)
    cache.get()
    once = len(evaluate_calls)
    cache.get()
    assert len(evaluate_calls) > once  # 未发事件的后台变更最迟 max_age 秒后反映
