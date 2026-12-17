"""范围外标记（_mark_out_of_scope）语义：目标集 = 各库最新一次运行的并集。

审计 #7 的回归保护：目标集以「扫描运行 ID 驱动的服务端子查询」表达，
不把数万级 resource_id 展开为绑定参数（SQLite 32766 上限）。
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from backend.app.persistence.db import _set_sqlite_pragmas
from backend.app.persistence.models import (
    Account,
    Base,
    CloudAsset,
    CloudResource,
    Library,
    LocalFile,
    ScanAssetResource,
    ScanRun,
    StorageRoot,
)


@pytest.fixture()
def env(tmp_path):
    eng = create_engine(f"sqlite+pysqlite:///{tmp_path/'s.db'}")
    event.listen(eng, "connect", _set_sqlite_pragmas)
    Base.metadata.create_all(eng)
    with Session(eng) as s, s.begin():
        s.add(Account(id=1, opaque_account_key="t"))
        s.add(Library(id=1, account_id=1, external_library_id="primary-library"))
        s.add(StorageRoot(id=1, label="photos", root_path=str(tmp_path / "photos")))
        s.flush()
        for rid in (11, 12):
            s.add(
                CloudResource(
                    id=rid, library_id=1, external_resource_key=f"k{rid}",
                    version_key="v1", role="original_image",
                )
            )
            s.add(
                LocalFile(
                    resource_id=rid, storage_root_id=1, relative_path=f"f{rid}.jpg",
                    size_bytes=10, sha256="a" * 64, verify_level="TRANSFER_VERIFIED",
                    state="ACTIVE",
                )
            )
        s.add(
            ScanRun(
                id=1, library_id=1, policy_version="p", state="COMPLETE",
                started_at=datetime.now(UTC), finished_at=datetime.now(UTC),
                observed_unique_count=1, terminal_observed=True,
                coverage_state="COMPLETE_OBSERVED", manifest_digest="D1",
            )
        )
        s.add(CloudAsset(id=1, library_id=1, external_asset_id="a1"))
        s.flush()  # 父行先落（无 ORM relationship，UoW 不排序 FK 依赖）
        s.add(ScanAssetResource(scan_id=1, asset_id=1, resource_id=11, required=True))
    return {"engine": eng, "session_factory": sessionmaker(bind=eng, expire_on_commit=False)}


def _container(env):
    from backend.app.service import ServiceContainer

    return ServiceContainer(db_url=f"sqlite+pysqlite:///{env['engine'].url.database}")


def test_out_of_scope_marks_only_files_outside_latest_runs(env):
    from types import SimpleNamespace

    container = _container(env)
    runtime = SimpleNamespace(
        account_id=1,
        library_runs={"primary-library": {"last_scan_run_id": 1, "confirmation_run_id": None}},
    )
    container._mark_out_of_scope(runtime)

    with Session(env["engine"]) as s:
        states = dict(s.execute(select(LocalFile.resource_id, LocalFile.state)).all())
    assert states[11] == "ACTIVE"  # 在最新运行目标集内
    assert states[12] == "OUT_OF_SCOPE"  # 不在任何目标集 → 范围外


def test_out_of_scope_without_runs_marks_everything_out_of_scope(env):
    """无任何目标运行 → 目标集为空 → 全部文件标 OUT_OF_SCOPE（与实现一致）。"""
    from types import SimpleNamespace

    container = _container(env)
    runtime = SimpleNamespace(
        account_id=1,
        library_runs={"primary-library": {"last_scan_run_id": None, "confirmation_run_id": None}},
    )
    container._mark_out_of_scope(runtime)

    with Session(env["engine"]) as s:
        states = dict(s.execute(select(LocalFile.resource_id, LocalFile.state)).all())
    # 无任何目标运行（scope_scan_ids 为空）→ 不加 not_in 过滤，全部标记范围外
    assert states  # 前置数据确实存在，断言非空集
    assert all(state == "OUT_OF_SCOPE" for state in states.values())


def test_last_scoped_scan_run_id_only_sees_in_scope_libraries(env):
    """仪表盘「最近一次扫描」只看范围内库：范围外的旧失败不再顶在横幅上。"""
    from types import SimpleNamespace

    container = _container(env)
    runtime = SimpleNamespace(
        account_id=1,
        library_runs={
            "primary-library": {"last_scan_run_id": 3, "confirmation_run_id": None},
            "shared-lib:X": {"last_scan_run_id": 4, "confirmation_run_id": None},
        },
    )
    runtime.run_pointers = lambda ext_id: runtime.library_runs.setdefault(
        ext_id, {"last_scan_run_id": None, "confirmation_run_id": None}
    )
    container.account_runtimes[1] = runtime
    container.account_order.append(1)
    container.selected_scopes = lambda aid: [SimpleNamespace(external_library_id="shared-lib:X")]
    # 主库虽是更新的失败，但已移出范围 → 返回范围内共享库的 run
    assert container.last_scoped_scan_run_id() == 4
    # 主库回到范围内 → 诚实返回其最新 run（不隐藏真实失败）
    container.selected_scopes = lambda aid: [SimpleNamespace(external_library_id="primary-library")]
    assert container.last_scoped_scan_run_id() == 3
    # 范围内从未扫描 → None
    container.selected_scopes = lambda aid: []
    assert container.last_scoped_scan_run_id() is None
