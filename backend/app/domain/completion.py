"""备份完成判定引擎（spec §11 —— 核心承诺）—— 纯判定层。

本模块不含任何框架依赖（无 SQLAlchemy / ORM models）：查询由
`persistence/repos.load_completion_inputs` 完成（返回 `CompletionInputs`
纯数据），编排由 `domain/completion_evaluator.CompletionEvaluator` 承担。
结构测试守护本模块的 import 集合（断言零持久化框架符号）。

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

from backend.app.domain.enums import (
    CoverageState,
    ScanState,
    SyncTaskState,
    VerifyLevel,
)


@dataclass
class CompletionInputs:
    """一次完成判定所需的全部查询产物（纯数据，由查询层组装）。

    元组字段保持与 SQL 行序一致，避免查询层与判定层之间的二次映射。
    """

    scan_found: bool
    # 扫描事实
    scan_state: str = ""
    coverage_state: str | None = None
    terminal_observed: bool | None = None
    scan_error_code: str | None = None
    observed_unique_count: int | None = None
    scan_finished_at: datetime | None = None
    manifest_digest: str | None = None
    # 确认扫描（None = 尚无确认扫描；bool = 比对结果）
    confirmation_matches: bool | None = None
    # 目标集 (asset_id, resource_id, required)
    sar_rows: list[tuple[int, int, bool]] = field(default_factory=list)
    # 必需资产的期望组件 (asset_id, external_asset_id, expected_roles_json)
    asset_rows: list[tuple[int, str, str | None]] = field(default_factory=list)
    # 角色映射 (resource_id, role)
    role_rows: list[tuple[int, str]] = field(default_factory=list)
    # 本地文件 (resource_id, verify_level, state)
    local_rows: list[tuple[int, str, str]] = field(default_factory=list)
    # 字节进度（join 目标集批量查询）
    expected_sizes: dict[int, int | None] = field(default_factory=dict)
    local_bytes: dict[int, int] = field(default_factory=dict)
    # 任务面 (state, count)
    task_state_counts: list[tuple[str, int]] = field(default_factory=list)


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
    # 「已在本机」分子（展示进度口径）：本地有未损坏且 ≥ SIZE_MATCH 的文件。
    # 含扫描期本地索引命中、尚在后台哈希核验的文件；complete 判定不看这两个数，
    # 仍只认 resource_complete / asset_complete（≥ 最低校验等级）。
    asset_on_disk: int = 0
    resource_on_disk: int = 0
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
    pending_bytes: int = 0
    pending_unknown: int = 0
    unresolved_tasks: int = 0
    failed_tasks: int = 0
    waiting_retry: int = 0
    waiting_auth: bool = False
    corrupted_resources: int = 0
    insufficiently_verified_resources: int = 0
    # 本地已有但仅 SIZE_MATCH（扫描期本地索引命中，未哈希核验）的必需资源数。
    # 展示口径：仪表盘「本地已有（未核验）」；不计入 complete 判定。
    size_match_only_resources: int = 0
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
            "asset_on_disk": self.asset_on_disk,
            "resource_on_disk": self.resource_on_disk,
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
                "pending_bytes": self.pending_bytes,
                "pending_unknown": self.pending_unknown,
                "incremental": self.coverage == "INCREMENTAL",
                "unresolved_tasks": self.unresolved_tasks,
                "failed_tasks": self.failed_tasks,
                "waiting_retry": self.waiting_retry,
                "waiting_auth": self.waiting_auth,
                "corrupted_resources": self.corrupted_resources,
                "insufficiently_verified_resources": self.insufficiently_verified_resources,
                "size_match_only_resources": self.size_match_only_resources,
            },
            "empty_library": self.empty_library,
            "zero_required_tracked": self.zero_required_tracked,
            "problems": self.problems,
        }


def evaluate_completion(
    inputs: CompletionInputs,
    *,
    scan_run_id: int,
    min_level: VerifyLevel,
) -> CompletionEvaluation:
    """纯判定：查询产物 → 完成判定结果（无 IO、无框架）。"""
    ev = CompletionEvaluation(
        complete=False,
        state_label="覆盖不确定",
        scan_run_id=scan_run_id,
        coverage=inputs.coverage_state,
        scan_finished_at=inputs.scan_finished_at,
        min_verify_level=min_level.value,
    )
    if not inputs.scan_found:
        ev.problems.append("scan run not found")
        return ev

    ev.coverage_ok = (
        inputs.scan_state == ScanState.COMPLETE.value
        and inputs.coverage_state == CoverageState.COMPLETE_OBSERVED.value
        and inputs.terminal_observed is True
    )
    ev.validation_passed = inputs.scan_error_code is None
    ev.empty_library = (inputs.observed_unique_count or 0) == 0 and ev.coverage_ok
    ev.confirmation_scan_matches = inputs.confirmation_matches

    _evaluate_target_set(inputs, ev, min_level)
    _evaluate_tasks(inputs, ev)

    # 观察到资产但零必需资源：分母为 0 ≠ 备份完成（组件未纳管即宣称完成是撒谎）
    ev.zero_required_tracked = ev.asset_denominator == 0 and not ev.empty_library
    if ev.zero_required_tracked:
        ev.problems.append(
            "scan observed assets but tracked zero required resources "
            "(component parse produced nothing usable)"
        )
    _decide_label(ev)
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
        ev.state_label = f"已验证备份（范围：当前清单；时间点：{ev.scan_finished_at}；校验等级：{min_level.value}）"
    return ev


# ---------- 目标资源集合（纯计算） ----------


def _evaluate_target_set(
    inputs: CompletionInputs, ev: CompletionEvaluation, min_level: VerifyLevel
) -> None:
    required_by_asset: dict[int, set[int]] = {}
    required_resource_ids: set[int] = set()
    for asset_id, resource_id, required in inputs.sar_rows:
        if required:
            required_by_asset.setdefault(asset_id, set()).add(resource_id)
            required_resource_ids.add(resource_id)

    ev.resource_denominator = len(required_resource_ids)
    ev.asset_denominator = len({a for a, _rid, req in inputs.sar_rows if req})

    if not required_resource_ids:
        return

    # 期望组件缺失（T04）：上游声明 Live Photo 期望两个组件但只枚举到一个
    rid_to_role = dict(inputs.role_rows)
    for asset_id, external_id, expected_json in inputs.asset_rows:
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
    best: dict[int, int] = {}
    has_active_file: set[int] = set()
    for rid, level, state in inputs.local_rows:
        if state != "ACTIVE":
            continue
        has_active_file.add(rid)
        strength = VerifyLevel.strength(VerifyLevel(level))
        if rid not in best or strength > best[rid]:
            best[rid] = strength

    corrupt_ids = {
        rid for rid, level, state in inputs.local_rows
        if level == VerifyLevel.CORRUPT.value and state == "ACTIVE"
    }
    ev.corrupted_resources = len(corrupt_ids)

    min_strength = VerifyLevel.strength(min_level)
    for rid in required_resource_ids:
        expected = inputs.expected_sizes.get(rid)
        if expected is not None:
            ev.byte_known_resources += 1
            ev.byte_expected_bytes += expected
            downloaded = inputs.local_bytes.get(rid, 0)
            ev.byte_progress_bytes += min(downloaded, expected)
        else:
            # 大小未知：只计数，绝不冒充可估算进度（spec §11）
            ev.byte_unknown_resources += 1

        # Same outstanding set as the dashboard gate. SIZE_MATCH awaits local hashing.
        strength = best.get(rid, -1)
        if rid in corrupt_ids or (strength < min_strength and strength != VerifyLevel.strength(VerifyLevel.SIZE_MATCH)):
            if expected is None:
                ev.pending_unknown += 1
            else:
                ev.pending_bytes += expected

        if rid in corrupt_ids:
            ev.insufficiently_verified_resources += 1
            continue
        if strength >= min_strength:
            ev.resource_complete += 1
        elif rid in has_active_file:
            # 有文件但校验不足（如仅 SIZE_MATCH）→ 不得视为已验证
            ev.insufficiently_verified_resources += 1
            if strength == VerifyLevel.strength(VerifyLevel.SIZE_MATCH):
                ev.size_match_only_resources += 1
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

    # 已在本机（展示进度）：未损坏且至少 SIZE_MATCH。与 complete 判定分离——
    # 本地索引命中但后台哈希核验未完成的文件算进度，不算已验证。
    on_disk_strength = VerifyLevel.strength(VerifyLevel.SIZE_MATCH)
    on_disk = {
        rid for rid in required_resource_ids
        if rid not in corrupt_ids and best.get(rid, -1) >= on_disk_strength
    }
    ev.resource_on_disk = len(on_disk)
    ev.asset_on_disk = sum(
        1 for req_ids in required_by_asset.values()
        if req_ids and all(rid in on_disk for rid in req_ids)
    )


# ---------- 任务面（纯计算） ----------


def _evaluate_tasks(inputs: CompletionInputs, ev: CompletionEvaluation) -> None:
    # 与查询层口径一致：任务面仅统计必需目标集（无必需资源 → 不计任务）
    if not any(req for _a, _r, req in inputs.sar_rows):
        return
    for state, count in inputs.task_state_counts:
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


# ---------- 状态标签（纯计算） ----------


def _decide_label(ev: CompletionEvaluation) -> None:
    if ev.waiting_auth:
        ev.state_label = "等待认证"
    elif ev.failed_tasks > 0:
        ev.state_label = "存在失败"
    elif ev.unresolved_tasks > 0 and ev.waiting_retry == ev.unresolved_tasks:
        # RETRY_WAIT 已计入 unresolved_tasks：仅当 unresolved 全部为退避等待
        # 时标「等待重试」（旧顺序把该分支排在 unresolved 之后，永不可达）
        ev.state_label = "等待重试"
    elif ev.unresolved_tasks > 0:
        ev.state_label = "下载中"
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
