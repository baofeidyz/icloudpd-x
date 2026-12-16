"""T01：10,000 个模拟 Asset、多页资源 —— 目标集合精确，数量与身份均匹配。"""

from __future__ import annotations

import time

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session, sessionmaker

from backend.app.adapters.fake.adapter import FakeAdapter, FakeAssetSpec, FakeResourceSpec
from backend.app.domain.enums import MediaType, ResourceRole, ScanState
from backend.app.inventory.scanner import InventoryScanner
from backend.app.persistence.db import _set_sqlite_pragmas
from backend.app.persistence.models import (
    Account,
    Base,
    CloudAsset,
    CloudResource,
    ScanAssetResource,
)

N_ASSETS = 10_000
PAGE_SIZE = 500


@pytest.fixture(scope="module")
def scanned(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("t01")
    eng = create_engine(f"sqlite+pysqlite:///{tmp/'t01.db'}")
    event.listen(eng, "connect", _set_sqlite_pragmas)
    Base.metadata.create_all(eng)
    with Session(eng) as session:
        session.add(Account(id=1, opaque_account_key="t01"))
        session.commit()

    assets = []
    for i in range(N_ASSETS):
        assets.append(
            FakeAssetSpec(
                asset_id=f"asset-{i:06d}",
                media_type=MediaType.IMAGE,
                resources=[FakeResourceSpec(key=f"res-{i:06d}", version="v1", size=1024)],
            )
        )
    # 混入 Live Photo（双资源）与共享 Master 场景
    assets[7].resources.append(
        FakeResourceSpec(
            key="res-000007-mov", version="v1", role=ResourceRole.LIVE_MOTION, media_type=MediaType.VIDEO
        )
    )
    adapter = FakeAdapter(assets, page_size=PAGE_SIZE)
    adapter._auth = "AUTHENTICATED"

    session_factory = sessionmaker(bind=eng, expire_on_commit=False)
    start = time.monotonic()
    run_id = InventoryScanner(adapter, page_size=PAGE_SIZE).run(session_factory, 1, "primary")
    elapsed = time.monotonic() - start
    return {"run_id": run_id, "engine": eng, "session_factory": session_factory, "elapsed": elapsed}


def test_t01_completes_with_exact_counts(scanned):
    from backend.app.persistence.models import ScanRun

    with Session(scanned["engine"]) as session:
        run = session.get(ScanRun, scanned["run_id"])
        assert run.state == ScanState.COMPLETE.value
        assert run.coverage_state == "COMPLETE_OBSERVED"
        assert run.page_count == (N_ASSETS + PAGE_SIZE - 1) // PAGE_SIZE
        assert run.observed_unique_count == N_ASSETS
        assert run.expected_asset_count == N_ASSETS

        asset_rows = session.scalar(select(func.count(CloudAsset.id)))
        assert asset_rows == N_ASSETS

        # Live Photo asset 有两个资源；其余各一个 → 总资源 = N + 1
        resource_rows = session.scalar(select(func.count(CloudResource.id)))
        assert resource_rows == N_ASSETS + 1

        sar_rows = session.scalar(select(func.count()).select_from(ScanAssetResource))
        assert sar_rows == N_ASSETS + 1


def test_t01_identity_integrity(scanned):
    with Session(scanned["engine"]) as session:
        # 每个 asset 的外部身份都在集合内且唯一
        ids = session.scalars(select(CloudAsset.external_asset_id)).all()
        assert len(ids) == len(set(ids)) == N_ASSETS
        assert min(ids) == "asset-000000" and max(ids) == "asset-009999"

        # Live Photo 资源关联正确
        live = session.scalars(
            select(CloudResource.external_resource_key).where(
                CloudResource.role == ResourceRole.LIVE_MOTION.value
            )
        ).all()
        assert live == ["res-000007-mov"]


def test_t01_manifest_matches_rerun(scanned):
    from backend.app.persistence.models import ScanRun

    with Session(scanned["engine"]) as session:
        d1 = session.get(ScanRun, scanned["run_id"]).manifest_digest

    adapter = FakeAdapter(
        [
            FakeAssetSpec(
                asset_id=f"asset-{i:06d}",
                media_type=MediaType.IMAGE,
                resources=[FakeResourceSpec(key=f"res-{i:06d}", version="v1", size=1024)],
            )
            for i in range(N_ASSETS)
        ],
        page_size=PAGE_SIZE,
    )
    # 与首次扫描完全一致的 Live Photo 组件
    adapter.assets[7].resources.append(
        FakeResourceSpec(
            key="res-000007-mov", version="v1", role=ResourceRole.LIVE_MOTION, media_type=MediaType.VIDEO
        )
    )
    adapter._auth = "AUTHENTICATED"
    run2 = InventoryScanner(adapter, page_size=PAGE_SIZE).run(scanned["session_factory"], 1, "primary")
    with Session(scanned["engine"]) as session:
        d2 = session.get(ScanRun, run2).manifest_digest
    assert d1 == d2
