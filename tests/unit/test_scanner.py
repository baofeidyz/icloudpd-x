"""扫描器单元测试：T02/T03 场景 + 正常扫描 + 协议异常矩阵。"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from backend.app.adapters.fake.adapter import (
    FakeAdapter,
    FakeAssetSpec,
    FakeFaults,
    FakeResourceSpec,
)
from backend.app.domain.enums import MediaType, ResourceRole, ScanState
from backend.app.inventory.scanner import InventoryScanner, _hash
from backend.app.persistence.db import _set_sqlite_pragmas
from backend.app.persistence.models import Account, Base, CloudAsset, ScanRun


@pytest.fixture()
def session_factory(tmp_path):
    eng = create_engine(f"sqlite+pysqlite:///{tmp_path/'scan.db'}")
    event.listen(eng, "connect", _set_sqlite_pragmas)
    Base.metadata.create_all(eng)
    with Session(eng) as session:
        session.add(Account(id=1, opaque_account_key="test-account"))
        session.commit()
    return sessionmaker(bind=eng, expire_on_commit=False)


def make_adapter(n=10, page_size=4, faults=None):
    assets = [
        FakeAssetSpec(
            asset_id=f"asset-{i:05d}",
            media_type=MediaType.IMAGE,
            resources=[FakeResourceSpec(key=f"res-{i:05d}", version="v1", size=100)],
        )
        for i in range(n)
    ]
    adapter = FakeAdapter(assets, faults=faults, page_size=page_size)
    adapter._auth = "AUTHENTICATED"
    return adapter


def load_run(session_factory, run_id):
    with Session(session_factory.kw["bind"]) as session:
        return session.get(ScanRun, run_id)


def test_normal_scan_completes(session_factory):
    scanner = InventoryScanner(make_adapter(10, page_size=4), page_size=4)
    run_id = scanner.run(session_factory, account_id=1, external_library_id="primary-library")
    run = load_run(session_factory, run_id)
    assert run.state == ScanState.COMPLETE.value
    assert run.coverage_state == "COMPLETE_OBSERVED"
    assert run.terminal_observed is True
    assert run.page_count == 3  # 10 assets / 4 per page
    assert run.observed_unique_count == 10
    assert run.duplicate_count == 0
    assert run.manifest_digest


def test_scan_is_idempotent_on_rerun(session_factory):
    """重复扫描同一云端：资源 upsert 幂等，不产生重复 cloud_asset 行。"""
    adapter = make_adapter(10, page_size=4)
    scanner = InventoryScanner(adapter, page_size=4)
    run1 = scanner.run(session_factory, 1, "primary-library")
    run2 = scanner.run(session_factory, 1, "primary-library", previous_run_id=run1)
    with Session(session_factory.kw["bind"]) as session:
        assets = session.scalars(select(CloudAsset)).all()
        assert len(assets) == 10
        assert len({a.external_asset_id for a in assets}) == 10
    r2 = load_run(session_factory, run2)
    assert r2.previous_run_id == run1


def test_protocol_error_yields_failed_scan(session_factory):
    """T02：中间页异常 → FAILED，不产生成功结论。"""
    adapter = make_adapter(10, page_size=4, faults=FakeFaults(page_error_on={1: "raise"}))
    scanner = InventoryScanner(adapter, page_size=4)
    run_id = scanner.run(session_factory, 1, "primary-library")
    run = load_run(session_factory, run_id)
    assert run.state == ScanState.FAILED.value
    assert run.coverage_state == "UNKNOWN"


def test_unexpected_empty_page_yields_failed_scan(session_factory):
    adapter = make_adapter(10, page_size=4, faults=FakeFaults(page_error_on={1: "empty_unexpected"}))
    scanner = InventoryScanner(adapter, page_size=4)
    run_id = scanner.run(session_factory, 1, "primary-library")
    run = load_run(session_factory, run_id)
    assert run.state == ScanState.FAILED.value


def test_shared_master_duplicates_counted_but_complete(session_factory):
    """T03：共享 Master → 同页重复计数暴露，扫描仍 COMPLETE。"""
    adapter = make_adapter(10, page_size=4, faults=FakeFaults(shared_master_asset_ids={"asset-00000"}))
    scanner = InventoryScanner(adapter, page_size=4)
    run_id = scanner.run(session_factory, 1, "primary-library")
    run = load_run(session_factory, run_id)
    assert run.state == ScanState.COMPLETE.value
    assert run.duplicate_count == 1  # 共享 Master 记录出现在其所在页一次，计数暴露
    assert run.observed_unique_count == 10  # 唯一 Asset 数不受重复记录影响


def test_count_mismatch_blocks_complete(session_factory):
    """云端计数与观测不一致 → INCOMPLETE（数量一致也不能证明集合相同，但不一致必须暴露）。"""
    adapter = make_adapter(10, page_size=4)
    # 注入：让最后一页 expected_total 与实际不符
    original_fetch = adapter.fetch_page

    def lying_fetch(library_id, cursor, page_size):
        page = original_fetch(library_id, cursor, page_size)
        if page.terminal:
            from backend.app.domain.dtos import ScanPageDTO

            page = ScanPageDTO(
                page_no=page.page_no,
                assets=page.assets,
                next_cursor=page.next_cursor,
                terminal=True,
                expected_total=99,  # 谎报云端总数
                duplicate_ids_in_page=0,
            )
        return page

    adapter.fetch_page = lying_fetch  # type: ignore[method-assign]
    scanner = InventoryScanner(adapter, page_size=4)
    run_id = scanner.run(session_factory, 1, "primary-library")
    run = load_run(session_factory, run_id)
    assert run.state == ScanState.INCOMPLETE.value


def test_unknown_component_exposed_as_warning(session_factory):
    """unknown 角色组件：暴露为 warning，不静默跳过，也不阻断 COMPLETE。"""
    assets = [
        FakeAssetSpec(
            asset_id="a1",
            media_type=MediaType.IMAGE,
            resources=[
                FakeResourceSpec(key="r1", version="v1", role=ResourceRole.ORIGINAL_IMAGE),
                FakeResourceSpec(key="rx", version="v1", role=ResourceRole.UNKNOWN),
            ],
        )
    ]
    adapter = FakeAdapter(assets, page_size=10)
    adapter._auth = "AUTHENTICATED"
    scanner = InventoryScanner(adapter, page_size=4)
    run_id = scanner.run(session_factory, 1, "primary-library")
    run = load_run(session_factory, run_id)
    assert run.state == ScanState.COMPLETE.value
    assert '"code": "UNKNOWN_COMPONENT"' in (run.error_detail or "")


def test_cursor_loop_detection(session_factory):
    """游标循环 → FAILED（协议校验：next_cursor 重复出现）。"""
    from backend.app.domain.dtos import ScanPageDTO

    class LoopingAdapter(FakeAdapter):
        def fetch_page(self, library_id, cursor, page_size):
            page = super().fetch_page(library_id, cursor, page_size)
            if not page.terminal and page.page_no == 1:
                # 永远回到第 1 页的 cursor
                return ScanPageDTO(
                    page_no=page.page_no,
                    assets=page.assets,
                    next_cursor="1",
                    terminal=False,
                    expected_total=page.expected_total,
                    duplicate_ids_in_page=0,
                )
            return page

    adapter = LoopingAdapter(
        [
            FakeAssetSpec(
                asset_id=f"a{i}",
                resources=[FakeResourceSpec(key=f"r{i}", version="v1")],
            )
            for i in range(10)
        ],
        page_size=4,
    )
    adapter._auth = "AUTHENTICATED"
    scanner = InventoryScanner(adapter, page_size=4)
    run_id = scanner.run(session_factory, 1, "primary-library")
    run = load_run(session_factory, run_id)
    assert run.state == ScanState.FAILED.value


def test_manifest_digest_stable_and_sensitive(session_factory):
    a = make_adapter(5, page_size=3)
    s = InventoryScanner(a, page_size=3)
    r1 = s.run(session_factory, 1, "primary-library")
    r2 = s.run(session_factory, 1, "primary-library")
    d1 = load_run(session_factory, r1).manifest_digest
    d2 = load_run(session_factory, r2).manifest_digest
    assert d1 == d2  # 同一集合 → 同一 digest

    # 集合变化 → digest 变化
    b = make_adapter(6, page_size=3)
    s2 = InventoryScanner(b, page_size=3)
    r3 = s2.run(session_factory, 1, "primary-library")
    assert load_run(session_factory, r3).manifest_digest != d1


def test_hash_helper():
    assert _hash(None) == "none"
    assert _hash("abc") != _hash("abd")
