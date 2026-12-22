"""完成判定引擎测试：T04（Live Photo 缺视频）、T11（确认扫描）、T17、空图库、分母展示。"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from backend.app.domain.completion_evaluator import CompletionEvaluator
from backend.app.domain.enums import VerifyLevel
from backend.app.persistence.db import _set_sqlite_pragmas
from backend.app.persistence.models import (
    Account,
    Base,
    CloudAsset,
    CloudResource,
    Library,
    LocalFile,
    ScanAsset,
    ScanAssetResource,
    ScanRun,
    StorageRoot,
)


@pytest.fixture()
def env(tmp_path):
    eng = create_engine(f"sqlite+pysqlite:///{tmp_path/'c.db'}")
    event.listen(eng, "connect", _set_sqlite_pragmas)
    Base.metadata.create_all(eng)
    with Session(eng) as s, s.begin():
        s.add(Account(id=1, opaque_account_key="t"))
        s.add(Library(id=1, account_id=1, external_library_id="l"))
        s.add(StorageRoot(id=1, label="photos", root_path="/tmp/nonexistent-photos"))
        s.flush()

    def add_run(run_id, state="COMPLETE", coverage="COMPLETE_OBSERVED", observed=0, digest="dig"):
        with Session(eng) as s, s.begin():
            s.add(
                ScanRun(
                    id=run_id, library_id=1, policy_version="p", state=state,
                    started_at=datetime.now(UTC), finished_at=datetime.now(UTC),
                    observed_unique_count=observed, terminal_observed=True,
                    coverage_state=coverage, manifest_digest=digest,
                )
            )

    def add_asset(aid, external_id, expected_roles=None, run_id=1):
        with Session(eng) as s, s.begin():
            existing = s.get(CloudAsset, aid)
            if existing is None:
                s.add(
                    CloudAsset(
                        id=aid, library_id=1, external_asset_id=external_id,
                        expected_roles_json=json.dumps(expected_roles) if expected_roles else None,
                    )
                )
            s.add(ScanAsset(scan_id=run_id, asset_id=aid))

    def add_resource(rid, key, role="original_image", size=100, version="v1"):
        with Session(eng) as s, s.begin():
            s.add(
                CloudResource(
                    id=rid, library_id=1, external_resource_key=key, version_key=version,
                    role=role, expected_size=size,
                )
            )

    def link(aid, rid, run_id=1, required=True):
        with Session(eng) as s, s.begin():
            s.add(ScanAssetResource(scan_id=run_id, asset_id=aid, resource_id=rid, required=required))

    def add_local(rid, size, level=VerifyLevel.TRANSFER_VERIFIED, state="ACTIVE", sha="a" * 64):
        with Session(eng) as s, s.begin():
            s.add(
                LocalFile(
                    resource_id=rid, storage_root_id=1, relative_path=f"f{rid}.jpg",
                    size_bytes=size, sha256=sha, verify_level=level.value, state=state,
                )
            )

    return {
        "engine": eng,
        "session_factory": sessionmaker(bind=eng, expire_on_commit=False),
        "add_run": add_run,
        "add_asset": add_asset,
        "add_resource": add_resource,
        "link": link,
        "add_local": add_local,
    }


def evaluator(env):
    return CompletionEvaluator(env["session_factory"], min_verify_level=VerifyLevel.TRANSFER_VERIFIED)


def test_all_verified_with_confirmation_is_complete(env):
    env["add_run"](1, observed=2, digest="D1")
    env["add_asset"](1, "a1")
    env["add_asset"](2, "a2")
    env["add_resource"](11, "r1")
    env["add_resource"](12, "r2")
    env["link"](1, 11)
    env["link"](2, 12)
    env["add_local"](11, 100)
    env["add_local"](12, 100)
    # 确认扫描：同 manifest
    env["add_run"](2, observed=2, digest="D1")
    env["add_asset"](1, "a1", run_id=2)
    env["add_asset"](2, "a2", run_id=2)
    env["link"](1, 11, run_id=2)
    env["link"](2, 12, run_id=2)

    ev = evaluator(env).evaluate(1, confirmation_run_id=2)
    assert ev.complete is True
    assert ev.state_label.startswith("已验证备份")
    s = ev.summary()
    assert s["asset_rate"] == 1.0 and s["resource_rate"] == 1.0
    assert s["denominators"] == {"assets": 2, "resources": 2}
    # UI 需要「分子 / 分母」形式展示，summary 必须同时暴露分子
    assert s["asset_complete"] == 2 and s["resource_complete"] == 2


def test_t04_live_photo_missing_video_blocks_completion(env):
    """T04：Live Photo 缺少视频组件 → Asset 不得标为完整，完成判定不通过。"""
    env["add_run"](1, observed=1, digest="D1")
    # 上游期望 live photo 有 image + live_motion 两个组件，但只枚举到 image
    env["add_asset"](1, "live1", expected_roles=["live_motion", "original_image"])
    env["add_resource"](11, "live1-img", role="original_image")
    env["link"](1, 11)
    env["add_local"](11, 100)
    env["add_run"](2, observed=1, digest="D1")
    env["add_asset"](1, "live1", expected_roles=["live_motion", "original_image"], run_id=2)
    env["link"](1, 11, run_id=2)

    ev = evaluator(env).evaluate(1, confirmation_run_id=2)
    assert ev.missing_components == 1
    assert ev.complete is False
    assert any("missing expected components" in p for p in ev.problems)


def test_confirmation_mismatch_blocks(env):
    """T11：确认扫描 manifest 不一致 → 不得完成。"""
    env["add_run"](1, observed=1, digest="D1")
    env["add_asset"](1, "a1")
    env["add_resource"](11, "r1")
    env["link"](1, 11)
    env["add_local"](11, 100)
    env["add_run"](2, observed=2, digest="D2")  # 云端已变化
    env["add_asset"](1, "a1", run_id=2)
    env["add_asset"](2, "a2", run_id=2)
    env["link"](1, 11, run_id=2)

    ev = evaluator(env).evaluate(1, confirmation_run_id=2)
    assert ev.confirmation_scan_matches is False
    assert ev.complete is False
    assert ev.state_label == "覆盖不确定" or ev.state_label == "待确认扫描"


def test_failed_task_blocks_and_label(env):
    env["add_run"](1, observed=1, digest="D1")
    env["add_asset"](1, "a1")
    env["add_resource"](11, "r1")
    env["link"](1, 11)
    env["add_run"](2, observed=1, digest="D1")
    env["add_asset"](1, "a1", run_id=2)
    env["link"](1, 11, run_id=2)
    with Session(env["engine"]) as s, s.begin():
        from backend.app.persistence.models import SyncTask

        s.add(SyncTask(resource_id=11, state="FAILED", last_error_code="TRANSFER_FAILED"))

    ev = evaluator(env).evaluate(1, confirmation_run_id=2)
    assert ev.failed_tasks == 1
    assert ev.complete is False
    assert ev.state_label == "存在失败"


def test_insufficient_verification_blocks(env):
    """仅有 SIZE_MATCH 等级 → 计入 insufficiently_verified，不得完成。"""
    env["add_run"](1, observed=1, digest="D1")
    env["add_asset"](1, "a1")
    env["add_resource"](11, "r1")
    env["link"](1, 11)
    env["add_local"](11, 100, level=VerifyLevel.SIZE_MATCH)
    env["add_run"](2, observed=1, digest="D1")
    env["add_asset"](1, "a1", run_id=2)
    env["link"](1, 11, run_id=2)

    ev = evaluator(env).evaluate(1, confirmation_run_id=2)
    assert ev.insufficiently_verified_resources == 1
    assert ev.resource_complete == 0
    assert ev.complete is False


def test_empty_library_not_100_percent(env):
    """T20：空图库 → 独立状态，分母 0 → rate None 而非 100%，不得 complete。"""
    env["add_run"](1, observed=0, digest="D0")
    env["add_run"](2, observed=0, digest="D0")
    ev = evaluator(env).evaluate(1, confirmation_run_id=2)
    assert ev.empty_library is True
    s = ev.summary()
    assert s["asset_rate"] is None
    assert s["resource_rate"] is None
    assert ev.complete is False
    assert ev.state_label == "空图库"


def test_scan_incomplete_no_false_complete(env):
    """扫描未 COMPLETE → 覆盖不确定，无论本地文件多完整。"""
    env["add_run"](1, state="INCOMPLETE", coverage="PARTIAL", observed=5, digest="X")
    ev = evaluator(env).evaluate(1)
    assert ev.coverage_ok is False
    assert ev.complete is False


def test_zero_required_resources_no_false_complete(env):
    """观察到资产但零必需资源（组件未纳管）→ 分母 0 ≠ 完成，绝不宣称"已验证备份"。

    真实场景：适配器枚举到 Asset 但组件解析为空（如 derivations 缺失/角色全部
    unknown）→ ScanAssetResource 无 required 行 → 分母 0、缺失计数全 0、
    empty_library=False。旧逻辑所有 AND 条件意外满足，会输出假的绿色"已验证备份"。
    """
    env["add_run"](1, observed=3, digest="D1")
    # 资产已观察，但没有任何 required 资源/本地文件
    env["add_asset"](1, "a1")
    env["add_asset"](2, "a2")
    env["add_asset"](3, "a3")
    env["add_run"](2, observed=3, digest="D1")
    env["add_asset"](1, "a1", run_id=2)
    env["add_asset"](2, "a2", run_id=2)
    env["add_asset"](3, "a3", run_id=2)

    ev = evaluator(env).evaluate(1, confirmation_run_id=2)
    assert ev.zero_required_tracked is True
    assert ev.complete is False
    assert ev.state_label == "覆盖不确定"
    assert any("zero required resources" in p for p in ev.problems)


def test_no_scan_means_not_started(env):
    """从未发起扫描（scan_run_id=None）→ 诚实标注"未开始"，不得谎称"扫描中"。"""
    ev = evaluator(env).evaluate(None)
    assert ev.state_label == "未开始"
    assert ev.complete is False
    assert ev.coverage is None


def test_byte_progress_reports_unknown_sizes(env):
    """字节进度仅统计大小已知资源；未知大小单独计数（spec §11）。"""
    env["add_run"](1, observed=2, digest="D1")
    env["add_asset"](1, "a1")
    env["add_asset"](2, "a2")
    env["add_resource"](11, "r1", size=300)
    env["add_resource"](12, "r2", size=None)  # 云端未知大小
    env["link"](1, 11)
    env["link"](2, 12)
    env["add_local"](11, 300)
    env["add_local"](12, 0)

    ev = evaluator(env).evaluate(1)
    s = ev.summary()
    assert s["byte_progress"]["known_resources"] == 1
    assert s["byte_progress"]["unknown_resources"] == 1
    assert s["byte_progress"]["bytes"] == 300
    # 期望字节分母只计大小已知资源（300），未知大小不计入
    assert s["byte_progress"]["expected_bytes"] == 300


def test_confirmation_scan_scheduling_gate():
    """6.3：确认扫描触发条件 —— 需要成功扫描 + 任务全部终态 + 间隔已过（逐账号）。"""
    from datetime import timedelta
    from unittest.mock import MagicMock

    from backend.app.scheduler.scheduler import BackupScheduler

    container = MagicMock()
    runtime = MagicMock()
    runtime.account_id = 1
    runtime.library_external_id = "primary-library"
    runtime.last_scan_run_id = None
    runtime.confirmation_run_id = None
    # 备份范围：library_runs 用真实 dict（调度器按 (账号, 库) 指针判定）
    library_runs = {"primary-library": {"last_scan_run_id": None, "confirmation_run_id": None}}
    runtime.library_runs = library_runs
    container.account_order = [1]
    container.account_runtimes = {1: runtime}

    def make_eval(coverage_ok, unresolved, finished_ago_minutes):
        ev = MagicMock()
        ev.coverage_ok = coverage_ok
        ev.unresolved_tasks = unresolved
        ev.waiting_retry = 0
        ev.scan_finished_at = datetime.now(UTC) - timedelta(minutes=finished_ago_minutes)
        return ev

    sched = BackupScheduler(container, confirmation_delay_minutes=15)

    def set_last(run_id):
        library_runs["primary-library"]["last_scan_run_id"] = run_id
        runtime.last_scan_run_id = run_id

    def set_confirmation(run_id):
        library_runs["primary-library"]["confirmation_run_id"] = run_id
        runtime.confirmation_run_id = run_id

    # 无扫描 → 不触发
    set_last(None)
    container.evaluator.evaluate.return_value = make_eval(True, 0, 60)
    sched._maybe_confirmation_scan()
    container.start_scan.assert_not_called()

    # 有扫描但任务未完成 → 不触发
    set_last(1)
    container.evaluator.evaluate.return_value = make_eval(True, 5, 60)
    sched._maybe_confirmation_scan()
    container.start_scan.assert_not_called()

    # 间隔未到 → 不触发
    container.evaluator.evaluate.return_value = make_eval(True, 0, 5)
    sched._maybe_confirmation_scan()
    container.start_scan.assert_not_called()

    # 条件齐备 → 触发一次，且 confirmation=True、按账号定位
    container.evaluator.evaluate.return_value = make_eval(True, 0, 30)
    container.start_scan.return_value = {"1:primary-library": 9}
    sched._maybe_confirmation_scan()
    container.start_scan.assert_called_once_with(confirmation=True, account_id=1)
    # 已确认后不再重复触发
    set_last(1)
    set_confirmation(9)
    container.evaluator.evaluate.return_value = make_eval(True, 0, 60)
    sched._maybe_confirmation_scan()
    container.start_scan.assert_called_once()


def test_waiting_retry_label_reachable(env):
    """审计 #9：RETRY_WAIT 已计入 unresolved_tasks，「等待重试」标签此前不可达。
    修正后：unresolved 全部为退避等待 → 等待重试。"""
    env["add_run"](1, observed=1, digest="D1")
    env["add_asset"](1, "a1")
    env["add_resource"](11, "r1")
    env["link"](1, 11)
    with Session(env["engine"]) as s, s.begin():
        from backend.app.persistence.models import SyncTask

        s.add(SyncTask(resource_id=11, state="RETRY_WAIT", last_error_code="RATE_LIMITED"))

    ev = evaluator(env).evaluate(1)
    assert ev.unresolved_tasks == 1
    assert ev.waiting_retry == 1
    assert ev.state_label == "等待重试"


def test_mixed_active_and_retry_shows_downloading(env):
    """存在活跃下载/排队时仍标「下载中」，不冒充「等待重试」。"""
    env["add_run"](1, observed=2, digest="D1")
    env["add_asset"](1, "a1")
    env["add_asset"](2, "a2")
    env["add_resource"](11, "r1")
    env["add_resource"](12, "r2")
    env["link"](1, 11)
    env["link"](2, 12)
    with Session(env["engine"]) as s, s.begin():
        from backend.app.persistence.models import SyncTask

        s.add(SyncTask(resource_id=11, state="RETRY_WAIT", last_error_code="RATE_LIMITED"))
        s.add(SyncTask(resource_id=12, state="PENDING"))

    ev = evaluator(env).evaluate(1)
    assert ev.state_label == "下载中"


def test_large_target_set_no_bind_param_overflow(env):
    """审计 #7：目标资源集合超过 SQLite 32766 绑定参数上限时，判定查询
    经 join/子查询求值，正常返回（旧 IN 展开会抛 too many SQL variables）。"""
    from sqlalchemy import insert

    env["add_run"](1, observed=1, digest="D1")
    N = 33000  # > 32766
    with Session(env["engine"]) as s, s.begin():
        s.execute(
            insert(CloudResource),
            [
                {
                    "id": rid,
                    "library_id": 1,
                    "external_resource_key": f"k{rid}",
                    "version_key": "v1",
                    "role": "original_image",
                    "expected_size": 100,
                }
                for rid in range(1, N + 1)
            ],
        )
        s.add(CloudAsset(id=1, library_id=1, external_asset_id="a1"))
        s.add(ScanAsset(scan_id=1, asset_id=1))
        s.execute(
            insert(ScanAssetResource),
            [
                {"scan_id": 1, "asset_id": 1, "resource_id": rid, "required": True}
                for rid in range(1, N + 1)
            ],
        )
        # 全部已验证 → 资源面完整
        s.execute(
            insert(LocalFile),
            [
                {
                    "resource_id": rid,
                    "storage_root_id": 1,
                    "relative_path": f"f{rid}.jpg",
                    "size_bytes": 100,
                    "sha256": "a" * 64,
                    "verify_level": VerifyLevel.TRANSFER_VERIFIED.value,
                    "state": "ACTIVE",
                }
                for rid in range(1, N + 1)
            ],
        )

    ev = evaluator(env).evaluate(1)  # 不带确认扫描：应为「待确认扫描」而非异常
    assert ev.resource_denominator == N
    assert ev.resource_complete == N
    assert ev.unresolved_tasks == 0
    assert ev.state_label == "待确认扫描"


def test_size_match_only_resource_counted_and_incomplete(env):
    """本地索引仅 SIZE_MATCH（无基线）：计入 size_match_only_resources，
    不计入 resource_complete，complete 仍 False（诚实原则）。"""
    env["add_run"](1, observed=1, digest="D1")
    env["add_asset"](1, "a1")
    env["add_resource"](11, "r1")
    env["link"](1, 11)
    env["add_local"](11, 100, level=VerifyLevel.SIZE_MATCH, sha=None)

    ev = evaluator(env).evaluate(1)
    assert ev.complete is False
    assert ev.resource_complete == 0
    assert ev.insufficiently_verified_resources == 1
    assert ev.size_match_only_resources == 1
    assert ev.summary()["factors"]["size_match_only_resources"] == 1


def test_transfer_verified_resource_not_counted_as_size_match_only(env):
    env["add_run"](1, observed=1, digest="D1")
    env["add_asset"](1, "a1")
    env["add_resource"](11, "r1")
    env["link"](1, 11)
    env["add_local"](11, 100)

    ev = evaluator(env).evaluate(1)
    assert ev.size_match_only_resources == 0


def test_on_disk_progress_counts_size_match_but_complete_stays_strict(env):
    """展示进度口径：SIZE_MATCH（本地索引、待后台核验）计入 on_disk 分子；
    complete 判定仍只认已核验分子。"""
    env["add_run"](1, observed=2, digest="D1")
    env["add_asset"](1, "a1")
    env["add_asset"](2, "a2")
    env["add_resource"](11, "r1")
    env["add_resource"](12, "r2")
    env["link"](1, 11)
    env["link"](2, 12)
    env["add_local"](11, 100)  # 已核验
    env["add_local"](12, 100, level=VerifyLevel.SIZE_MATCH, sha=None)  # 待核验

    ev = evaluator(env).evaluate(1)
    assert (ev.asset_complete, ev.resource_complete) == (1, 1)
    assert (ev.asset_on_disk, ev.resource_on_disk) == (2, 2)
    assert ev.complete is False
    s = ev.summary()
    assert (s["asset_on_disk"], s["resource_on_disk"]) == (2, 2)
