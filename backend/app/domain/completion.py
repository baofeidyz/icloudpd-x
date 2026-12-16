"""备份完成判定引擎（spec §11 —— 核心承诺）。

complete 公式（全部条件与）：
  coverage==COMPLETE_OBSERVED and validation_passed and confirmation_scan_matches
  and required_components_missing==0 and missing_assets==0 and missing_resources==0
  and unresolved_tasks==0 and failed_tasks==0 and corrupted_resources==0
  and insufficiently_verified_resources==0

规则：
- 检查仅限当前目标资源集合（选定成功扫描的必需资源）；历史失败任务不污染。
- 完整率必须展示分母；扫描未完成时不得出现 100%。
- 空图库单独状态，不用 0/0 计算成功。
- 最终状态区分：未开始/扫描中/覆盖不确定/下载中/等待认证/等待重试/存在失败/
  待确认扫描/已验证备份（附范围与时间点）。绝无无条件"全部永久完整"。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from backend.app.domain.enums import (
    CoverageState,
    ScanState,
    SyncTaskState,
    VerifyLevel,
)
from backend.app.domain.state_machines import ACTIVE_TASK_STATES, TERMINAL_TASK_STATES
from backend.app.persistence.models import (
    CloudAsset,
    LocalFile,
    ScanAssetResource,
    ScanRun,
    SyncTask,
)


@dataclass
class CompletionEvaluation:
    complete: bool
    state_label: str  # 对外状态（见 spec §11 最终状态枚举）
    scan_run_id: int | None
    coverage: str | None
    scan_finished_at: datetime | None
    min_verify_level: str

    # 完整率（含分母，空集分母以 None 表示"不适用"而非 100%）
    asset_complete: int = 0
    asset_denominator: int = 0
    resource_complete: int = 0
    resource_denominator: int = 0
    byte_progress_bytes: int = 0
    byte_expected_bytes: int = 0  # 已知大小资源的期望字节总和（分母，未知大小不计入）
    byte_known_resources: int = 0
    byte_unknown_resources: int = 0

    # 判定因子明细（全部展示给 UI）
    coverage_ok: bool = False
    validation_passed: bool = False
    confirmation_scan_matches: bool | None = None  # None = 尚无确认扫描
    missing_components: int = 0  # 上游期望组件缺失（T04）
    missing_assets: int = 0
    missing_resources: int = 0
    unresolved_tasks: int = 0
    failed_tasks: int = 0
    waiting_retry: int = 0
    waiting_auth: bool = False
    corrupted_resources: int = 0
    insufficiently_verified_resources: int = 0
    empty_library: bool = False
    # 观察到资产但零必需资源（适配器未解析出组件/角色全部未知）：
    # 分母为 0 不等于备份完成，绝不许宣称"已验证备份"（诚实原则）
    zero_required_tracked: bool = False
    problems: list[str] = field(default_factory=list)

    def summary(self) -> dict:
        return {
            "complete": self.complete,
            "state_label": self.state_label,
            "asset_rate": (
                None if self.asset_denominator == 0
                else round(self.asset_complete / self.asset_denominator, 4)
            ),
            "resource_rate": (
                None if self.resource_denominator == 0
                else round(self.resource_complete / self.resource_denominator, 4)
            ),
            "asset_complete": self.asset_complete,
            "resource_complete": self.resource_complete,
            "denominators": {
                "assets": self.asset_denominator,
                "resources": self.resource_denominator,
            },
            "byte_progress": {
                "bytes": self.byte_progress_bytes,
                "expected_bytes": self.byte_expected_bytes,
                "known_resources": self.byte_known_resources,
                "unknown_resources": self.byte_unknown_resources,
            },
            "factors": {
                "coverage_ok": self.coverage_ok,
                "validation_passed": self.validation_passed,
                "confirmation_scan_matches": self.confirmation_scan_matches,
                "missing_components": self.missing_components,
                "missing_assets": self.missing_assets,
                "missing_resources": self.missing_resources,
                "unresolved_tasks": self.unresolved_tasks,
                "failed_tasks": self.failed_tasks,
                "waiting_retry": self.waiting_retry,
                "waiting_auth": self.waiting_auth,
                "corrupted_resources": self.corrupted_resources,
                "insufficiently_verified_resources": self.insufficiently_verified_resources,
            },
            "empty_library": self.empty_library,
            "zero_required_tracked": self.zero_required_tracked,
            "problems": self.problems,
        }


class CompletionEvaluator:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        min_verify_level: VerifyLevel = VerifyLevel.TRANSFER_VERIFIED,
    ) -> None:
        self.session_factory = session_factory
        self.min_level = min_verify_level

    def evaluate(
        self,
        scan_run_id: int | None,
        *,
        confirmation_run_id: int | None = None,
    ) -> CompletionEvaluation:
        ev = CompletionEvaluation(
            complete=False,
            state_label="覆盖不确定",
            scan_run_id=scan_run_id,
            coverage=None,
            scan_finished_at=None,
            min_verify_level=self.min_level.value,
        )
        if scan_run_id is None:
            # 从未发起扫描：诚实标注"未开始"，不得谎称"扫描中"（spec §11 诚实原则）
            ev.state_label = "未开始"
            return ev

        with self.session_factory() as session:
            run = session.get(ScanRun, scan_run_id)
            if run is None:
                ev.state_label = "覆盖不确定"
                ev.problems.append("scan run not found")
                return ev

            ev.coverage = run.coverage_state
            ev.scan_finished_at = run.finished_at
            ev.coverage_ok = (
                run.state == ScanState.COMPLETE.value
                and run.coverage_state == CoverageState.COMPLETE_OBSERVED.value
                and run.terminal_observed is True
            )
            ev.validation_passed = run.error_code is None
            ev.empty_library = (run.observed_unique_count or 0) == 0 and ev.coverage_ok

            # 确认扫描：两次成功扫描 manifest 一致才允许 COMPLETE（T11）
            if confirmation_run_id is None:
                ev.confirmation_scan_matches = None
            else:
                conf = session.get(ScanRun, confirmation_run_id)
                ev.confirmation_scan_matches = bool(
                    conf
                    and conf.state == ScanState.COMPLETE.value
                    and conf.manifest_digest
                    and conf.manifest_digest == run.manifest_digest
                )

            self._evaluate_target_set(session, run, ev)
            self._evaluate_tasks(session, ev)

        # 观察到资产但零必需资源：分母为 0 ≠ 备份完成（组件未纳管即宣称完成是撒谎）
        ev.zero_required_tracked = ev.asset_denominator == 0 and not ev.empty_library
        if ev.zero_required_tracked:
            ev.problems.append(
                "scan observed assets but tracked zero required resources "
                "(component parse produced nothing usable)"
            )
        self._decide_label(ev)
        ev.complete = bool(
            ev.coverage_ok
            and ev.validation_passed
            and ev.confirmation_scan_matches is True
            and not ev.empty_library
            and not ev.zero_required_tracked
            and ev.missing_components == 0
            and ev.missing_assets == 0
            and ev.missing_resources == 0
            and ev.unresolved_tasks == 0
            and ev.failed_tasks == 0
            and ev.corrupted_resources == 0
            and ev.insufficiently_verified_resources == 0
        )
        if ev.complete:
            ev.state_label = f"已验证备份（范围：当前清单；时间点：{ev.scan_finished_at}；校验等级：{self.min_level.value}）"
        return ev

    # ---------- 目标资源集合 ----------

    def _evaluate_target_set(self, session: Session, run: ScanRun, ev: CompletionEvaluation) -> None:
        rows = session.execute(
            select(
                ScanAssetResource.asset_id,
                ScanAssetResource.resource_id,
                ScanAssetResource.required,
            ).where(ScanAssetResource.scan_id == run.id)
        ).all()
        required_by_asset: dict[int, set[int]] = {}
        required_resource_ids: set[int] = set()
        for asset_id, resource_id, required in rows:
            if required:
                required_by_asset.setdefault(asset_id, set()).add(resource_id)
                required_resource_ids.add(resource_id)

        ev.resource_denominator = len(required_resource_ids)
        ev.asset_denominator = len(
            set(a for a, _, req in rows if req)
        )

        if not required_resource_ids:
            return

        # 期望组件缺失（T04）：上游声明 Live Photo 期望两个组件但只枚举到一个
        asset_rows = session.execute(
            select(CloudAsset.id, CloudAsset.external_asset_id, CloudAsset.expected_roles_json).where(
                CloudAsset.id.in_(set(a for a, _, req in rows if req))
            )
        ).all()
        rid_to_role = self._role_map(session, [rid for _, rid, _req in rows])

        for asset_id, external_id, expected_json in asset_rows:
            expected = set(json.loads(expected_json)) if expected_json else set()
            if not expected:
                continue
            have = {rid_to_role.get(rid) for rid in required_by_asset.get(asset_id, set())}
            missing = expected - {r for r in have if r}
            if missing:
                ev.missing_components += 1
                ev.missing_assets += 1
                ev.problems.append(
                    f"asset {external_id} missing expected components: {sorted(missing)}"
                )

        # 本地校验状态
        local_rows = session.execute(
            select(LocalFile.resource_id, LocalFile.verify_level, LocalFile.state).where(
                LocalFile.resource_id.in_(required_resource_ids)
            )
        ).all()
        best: dict[int, int] = {}
        has_active_file: set[int] = set()
        for rid, level, state in local_rows:
            if state != "ACTIVE":
                continue
            has_active_file.add(rid)
            strength = VerifyLevel.strength(VerifyLevel(level))
            if rid not in best or strength > best[rid]:
                best[rid] = strength

        corrupt_ids = {
            rid for rid, level, state in local_rows
            if level == VerifyLevel.CORRUPT.value and state == "ACTIVE"
        }
        ev.corrupted_resources = len(corrupt_ids)

        # 字节进度：两条批量查询取齐全部必需资源（逐资源查询会随图库规模线性退化）
        expected_sizes = self._expected_sizes(session, run)
        local_bytes = self._local_bytes_by_resource(session, run)

        min_strength = VerifyLevel.strength(self.min_level)
        for rid in required_resource_ids:
            expected = expected_sizes.get(rid)
            if expected is not None:
                ev.byte_known_resources += 1
                ev.byte_expected_bytes += expected
                downloaded = local_bytes.get(rid, 0)
                ev.byte_progress_bytes += min(downloaded, expected)
            else:
                # 大小未知：只计数，绝不冒充可估算进度（spec §11）
                ev.byte_unknown_resources += 1

            if rid in corrupt_ids:
                ev.insufficiently_verified_resources += 1
                continue
            strength = best.get(rid, -1)
            if strength >= min_strength:
                ev.resource_complete += 1
            elif rid in has_active_file:
                # 有文件但校验不足（如仅 SIZE_MATCH）→ 不得视为已验证
                ev.insufficiently_verified_resources += 1
            else:
                ev.missing_resources += 1

        # Asset 完整率：所有必需资源达标才算完整（T04 由 missing_components 单独拦截）
        complete_assets = 0
        for req_ids in required_by_asset.values():
            if req_ids and all(
                best.get(rid, -1) >= min_strength for rid in req_ids
            ) and not (req_ids & corrupt_ids):
                complete_assets += 1
        ev.asset_complete = complete_assets

    def _role_map(self, session: Session, resource_ids: list[int]) -> dict[int, str]:
        from backend.app.persistence.models import CloudResource

        if not resource_ids:
            return {}
        rows = session.execute(
            select(CloudResource.id, CloudResource.role).where(CloudResource.id.in_(resource_ids))
        ).all()
        return dict(rows)

    # 以下两个批量查询经 scan_asset_resource 关联而非 IN 列表：
    # 不受 SQLite 绑定参数上限约束，图库再大也是常量次查询。
    def _expected_sizes(self, session: Session, run: ScanRun) -> dict[int, int | None]:
        from backend.app.persistence.models import CloudResource

        rows = session.execute(
            select(CloudResource.id, CloudResource.expected_size)
            .join(ScanAssetResource, ScanAssetResource.resource_id == CloudResource.id)
            .where(ScanAssetResource.scan_id == run.id, ScanAssetResource.required.is_(True))
        ).all()
        return dict(rows)

    def _local_bytes_by_resource(self, session: Session, run: ScanRun) -> dict[int, int]:
        rows = session.execute(
            select(LocalFile.resource_id, func.sum(LocalFile.size_bytes))
            .join(ScanAssetResource, ScanAssetResource.resource_id == LocalFile.resource_id)
            .where(
                ScanAssetResource.scan_id == run.id,
                ScanAssetResource.required.is_(True),
                LocalFile.state == "ACTIVE",
            )
            .group_by(LocalFile.resource_id)
        ).all()
        return {rid: int(total or 0) for rid, total in rows}

    # ---------- 任务面 ----------

    def _evaluate_tasks(self, session: Session, ev: CompletionEvaluation) -> None:
        target_ids = self._target_resource_ids(session, ev.scan_run_id)
        if not target_ids:
            return
        rows = session.execute(
            select(SyncTask.state, func.count()).where(
                SyncTask.resource_id.in_(target_ids)
            ).group_by(SyncTask.state)
        ).all()
        for state, count in rows:
            if state in (SyncTaskState.PENDING.value, SyncTaskState.DOWNLOADING.value, SyncTaskState.VERIFYING.value):
                ev.unresolved_tasks += count
            elif state == SyncTaskState.RETRY_WAIT.value:
                ev.waiting_retry += count
                ev.unresolved_tasks += count
            elif state == SyncTaskState.AUTH_REQUIRED.value:
                ev.waiting_auth = True
                ev.unresolved_tasks += count
            elif state == SyncTaskState.FAILED.value:
                ev.failed_tasks += count
        _ = TERMINAL_TASK_STATES, ACTIVE_TASK_STATES

    def _target_resource_ids(self, session: Session, scan_run_id: int) -> set[int]:
        return set(
            session.scalars(
                select(ScanAssetResource.resource_id).where(
                    ScanAssetResource.scan_id == scan_run_id,
                    ScanAssetResource.required.is_(True),
                )
            ).all()
        )

    # ---------- 状态标签 ----------

    def _decide_label(self, ev: CompletionEvaluation) -> None:
        if ev.waiting_auth:
            ev.state_label = "等待认证"
        elif ev.failed_tasks > 0:
            ev.state_label = "存在失败"
        elif ev.unresolved_tasks > 0:
            ev.state_label = "下载中"
        elif ev.waiting_retry > 0:
            ev.state_label = "等待重试"
        elif ev.coverage_ok and ev.confirmation_scan_matches is None and (
            ev.missing_resources == 0 and ev.unresolved_tasks == 0
        ):
            ev.state_label = "待确认扫描"
        elif ev.coverage_ok and not ev.validation_passed:
            ev.state_label = "覆盖不确定"
        elif not ev.coverage_ok and ev.coverage in (None, CoverageState.UNKNOWN.value):
            ev.state_label = "覆盖不确定"
        elif ev.empty_library:
            ev.state_label = "空图库"
        elif ev.zero_required_tracked:
            ev.state_label = "覆盖不确定"
