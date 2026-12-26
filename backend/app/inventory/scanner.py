"""全量扫描器（spec §6）。

硬性规则：
- 逐页短事务写入；任何解析失败/身份缺失/协议异常不静默，落 scan_run 问题清单。
- 只有符合真实分页终止语义且验证通过的扫描才 COMPLETE。
- 成功清单不可被失败扫描覆盖；失败扫描不推断云端删除。
- 游标循环、意外空页、无进展页、跨页重复 ID 均为协议异常。
- 同页重复记录（共享 Master）按协议区分：计数暴露，不视为异常。
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from backend.app.adapters.base import AuthRequiredError, PaginationProtocolError
from backend.app.domain.dtos import ScanPageDTO
from backend.app.domain.enums import ResourceRole, ScanState
from backend.app.domain.identity import normalize_external_asset_id
from backend.app.domain.policy import DEFAULT_POLICY, BackupPolicy
from backend.app.domain.state_machines import transition_scan
from backend.app.lifecycle import stopping
from backend.app.persistence.models import (
    CloudAsset,
    CloudResource,
    ScanAsset,
    ScanAssetResource,
    ScanPage,
    ScanRun,
    UneditedAsset,
)
from backend.app.persistence.repos import (
    get_or_create_library,
    upsert_cloud_asset,
    upsert_cloud_resource,
)

logger = logging.getLogger(__name__)

PROBLEM_FATAL = "fatal"  # 使扫描不可 COMPLETE
PROBLEM_WARNING = "warning"  # 暴露但不阻断（如 unknown 组件）


@dataclass
class ScanProblem:
    severity: str
    code: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {"severity": self.severity, "code": self.code, "detail": self.detail}


@dataclass
class ScanContext:
    run_id: int = 0
    library_id: int = 0
    observed_asset_ids: set[str] = field(default_factory=set)
    # 备份范围：多路由单运行（如相簿并集）。按路由独立去重——
    # 同路由跨页重复仍是协议异常；跨路由重复（同一资产出现在两个相簿）属预期。
    observed_by_route: dict[str, set[str]] = field(default_factory=dict)
    cross_route_duplicate_count: int = 0
    member_asset_row_ids: set[int] = field(default_factory=set)  # 已写入 ScanAsset 的内部 ID
    member_asset_resource_pairs: set[tuple[int, int]] = field(default_factory=set)
    duplicate_count: int = 0  # 同页重复（共享 Master，协议内正常）
    cross_page_duplicate_count: int = 0  # 同路由跨页重复（协议异常）
    unknown_component_count: int = 0
    expected_by_route: dict[str, int] = field(default_factory=dict)  # 云端计数（按路由，可能缺失）
    routes: list[str] = field(default_factory=list)
    problems: list[ScanProblem] = field(default_factory=list)
    final_state: str | None = None  # _finalize 落库后的终态（供进度回调）
    final_error_code: str | None = None
    edit_policy: str = "original"
    pages_done: int = 0  # 已落库页数（进度回调消费；正式计数仍以校验阶段入库为准）

    @property
    def expected_total(self) -> int | None:
        """云端计数：全部路由都提供才求和；任一路由缺失 → None（绝不冒充）。"""
        if not self.expected_by_route:
            return None
        if len(self.expected_by_route) < len(self.routes):
            return None
        return sum(self.expected_by_route.values())

    def has_fatal_problems(self) -> bool:
        return (
            any(p.severity == PROBLEM_FATAL for p in self.problems)
            or self.cross_page_duplicate_count > 0
        )


class InventoryScanner:
    def __init__(
        self,
        adapter,  # ICloudAdapter
        policy: BackupPolicy = DEFAULT_POLICY,
        page_size: int = 200,
    ) -> None:
        self.adapter = adapter
        self.policy = policy
        self.page_size = page_size

    # ---------- 入口 ----------

    def run(
        self,
        session_factory: sessionmaker[Session],
        account_id: int,
        external_library_id: str,
        previous_run_id: int | None = None,
        on_progress: Callable[[dict], None] | None = None,
        routes: list[str] | None = None,
        summary_out: dict | None = None,
        edit_policy: str = "original",
    ) -> int:
        """执行全量扫描，返回 scan_run.id。终态：COMPLETE/INCOMPLETE/FAILED。

        on_progress：逐页/逐阶段进度回调（实时进度与日志的数据源），结构化字段，
        绝不含 Apple ID/凭据等敏感内容。
        routes：备份范围路由（["library"] 单库；相簿模式为 ["album:<path>", ...]）。
        summary_out：可选输出参数，扫描终态后填充结构化摘要（计数 + 问题清单
        top-N，供扫描完成通知使用）；传入前须为空 dict。
        多路由单运行：同路由跨页重复仍是协议异常，跨路由重复属预期（同一资产
        可属多个相簿）。
        """
        ctx = ScanContext(edit_policy=edit_policy)
        ctx.routes = list(routes) if routes else ["library"]
        # photo_size 按账号解析的数据源：扫描前登记账号（适配器无此方法则忽略）
        set_scan_account = getattr(self.adapter, "set_scan_account", None)
        if callable(set_scan_account):
            set_scan_account(account_id)
        with session_factory() as session, session.begin():
            library = get_or_create_library(session, account_id, external_library_id)
            ctx.library_id = library.id
            run = ScanRun(
                library_id=library.id,
                policy_version=self.policy.version,
                state=ScanState.CREATED.value,
                previous_run_id=previous_run_id,
            )
            session.add(run)
            session.flush()
            ctx.run_id = run.id
            run.state = transition_scan(ScanState.CREATED, ScanState.SCANNING).value

        _emit(on_progress, ctx, phase="started")
        try:
            self._enumerate_routes(session_factory, ctx, on_progress)
            if stopping.is_set():
                self._finalize(session_factory, ctx, ScanState.CANCELLED,
                               error_code="INTERRUPTED", coverage_state="UNKNOWN")
            else:
                self._validate_and_finalize(session_factory, ctx, on_progress)
        except PaginationProtocolError as exc:
            logger.warning("scan %s pagination protocol failure: %s", ctx.run_id, exc.message)
            ctx.problems.append(ScanProblem(PROBLEM_FATAL, exc.code, exc.message))
            self._finalize(
                session_factory,
                ctx,
                ScanState.FAILED,
                error_code=exc.code,
                coverage_state="UNKNOWN",
            )
        except AuthRequiredError as exc:
            # 认证失效 ≠ 协议错误：显式语义供前端引导重新认证（审计 minor 修复）
            logger.warning("scan %s aborted: auth required (%s)", ctx.run_id, exc.message)
            ctx.problems.append(ScanProblem(PROBLEM_FATAL, exc.code, exc.message))
            self._finalize(
                session_factory,
                ctx,
                ScanState.FAILED,
                error_code="AUTH_REQUIRED",
                coverage_state="UNKNOWN",
            )
        except Exception as exc:  # noqa: BLE001 —— 任何异常都不允许静默
            logger.exception("scan %s failed unexpectedly", ctx.run_id)
            ctx.problems.append(ScanProblem(PROBLEM_FATAL, "UNKNOWN", str(exc)))
            self._finalize(
                session_factory, ctx, ScanState.FAILED, error_code="UNKNOWN", coverage_state="UNKNOWN"
            )
        _emit(on_progress, ctx, phase="done", error_code=ctx.final_error_code)
        if summary_out is not None:
            summary_out.clear()
            summary_out.update(
                {
                    "pages_done": ctx.pages_done,
                    "observed_unique": len(ctx.observed_asset_ids),
                    "expected_total": ctx.expected_total,
                    "duplicate_count": ctx.duplicate_count,
                    "unknown_component_count": ctx.unknown_component_count,
                    "problem_count": len(ctx.problems),
                    # 只带 top-3（按致命优先），其余留在 WebUI 扫描页；跨页/跨路由
                    # 重复属协议异常，severity 已含分级信息
                    "problems": [p.to_dict() for p in ctx.problems[:3]],
                }
            )
        return ctx.run_id

    # ---------- 分页枚举 ----------

    def _enumerate_routes(
        self,
        session_factory: sessionmaker[Session],
        ctx: ScanContext,
        on_progress: Callable[[dict], None] | None = None,
    ) -> None:
        """多路由顺序枚举（备份范围）：每路由独立分页协议校验与去重。"""
        for route in ctx.routes:
            self._enumerate_pages(session_factory, ctx, route, on_progress)

    def _enumerate_pages(
        self,
        session_factory: sessionmaker[Session],
        ctx: ScanContext,
        route: str,
        on_progress: Callable[[dict], None] | None = None,
    ) -> None:
        cursor: str | None = None
        seen_cursors: set[str | None] = set()
        page_no = 0
        terminal = False

        while not terminal:
            if stopping.is_set():
                return
            page = self.adapter.fetch_page(route, cursor, self.page_size)

            # ---- 协议校验（异常必须显式抛出，绝不静默吞掉；按路由独立判定）----
            if page.next_cursor is not None and page.next_cursor in seen_cursors:
                raise PaginationProtocolError(
                    "PAGINATION_INCOMPLETE", f"cursor loop: {page.next_cursor} revisited"
                )
            if len(page.assets) == 0 and not page.terminal:
                raise PaginationProtocolError(
                    "PAGINATION_INCOMPLETE", f"unexpected empty page {page.page_no}"
                )
            if page.page_no != page_no:
                raise PaginationProtocolError(
                    "PAGINATION_INCOMPLETE",
                    f"page order/no-progress: got {page.page_no}, want {page_no}",
                )

            if page.expected_total is not None:
                # 云端计数按路由独立记录；同路由内出现多个不同值视为协议异常
                known = ctx.expected_by_route.get(route)
                if known is None:
                    ctx.expected_by_route[route] = page.expected_total
                elif known != page.expected_total:
                    ctx.problems.append(
                        ScanProblem(
                            PROBLEM_WARNING,
                            "COUNT_CHANGED_DURING_SCAN",
                            f"cloud total changed {known} -> {page.expected_total}",
                        )
                    )
                    ctx.expected_by_route[route] = page.expected_total

            seen_cursors.add(cursor)
            self._persist_page(session_factory, ctx, page_no, page, route)
            ctx.pages_done += 1
            _emit(
                on_progress,
                ctx,
                phase="scanning",
                page_no=page_no,
                page_items=len(page.assets),
                route=route,
            )

            if page.terminal:
                terminal = True
                if page.next_cursor is not None:
                    raise PaginationProtocolError(
                        "PAGINATION_INCOMPLETE", "terminal page must not carry next_cursor"
                    )
            else:
                if page.next_cursor is None:
                    raise PaginationProtocolError(
                        "PAGINATION_INCOMPLETE",
                        f"page {page.page_no} not terminal but without next_cursor",
                    )
                cursor = page.next_cursor
                page_no += 1

    def _persist_page(
        self,
        session_factory: sessionmaker[Session],
        ctx: ScanContext,
        page_no: int,
        page: ScanPageDTO,
        route: str = "library",
    ) -> None:
        """逐页短事务：资源幂等 upsert + 扫描成员关系 + 页记录。"""
        with session_factory() as session, session.begin():
            page_ids: set[str] = set()
            page_status = "OK"
            route_obs = ctx.observed_by_route.setdefault(route, set())

            for asset in page.assets:
                external_id = normalize_external_asset_id(asset.external_asset_id)
                if external_id in page_ids:
                    # 同页重复：共享 Master 属协议内行为，计数暴露（T03）
                    ctx.duplicate_count += 1
                    page_status = "DUPLICATE_ITEMS"
                elif external_id in route_obs:
                    # 同路由跨页重复：分页重叠，协议异常
                    ctx.cross_page_duplicate_count += 1
                    ctx.problems.append(
                        ScanProblem(
                            PROBLEM_FATAL,
                            "CROSS_PAGE_DUPLICATE",
                            f"asset {external_id} appeared on multiple pages",
                        )
                    )
                    page_status = "ERROR"
                elif external_id in ctx.observed_asset_ids:
                    # 跨路由重复：同一资产属多个相簿/路由，属预期行为，仅计数
                    ctx.cross_route_duplicate_count += 1
                page_ids.add(external_id)
                route_obs.add(external_id)
                ctx.observed_asset_ids.add(external_id)

                cloud_asset = upsert_cloud_asset(session, ctx.library_id, asset)
                if cloud_asset.id not in ctx.member_asset_row_ids:
                    # 共享 Master 的重复记录只写一次成员关系（复合主键约束）
                    ctx.member_asset_row_ids.add(cloud_asset.id)
                    session.add(ScanAsset(scan_id=ctx.run_id, asset_id=cloud_asset.id))
                    if asset.confirmed_unedited:
                        session.add(UneditedAsset(scan_id=ctx.run_id, asset_id=cloud_asset.id))

                for resource in asset.resources:
                    if resource.role == ResourceRole.UNKNOWN:
                        ctx.unknown_component_count += 1
                        ctx.problems.append(
                            ScanProblem(
                                PROBLEM_WARNING,
                                "UNKNOWN_COMPONENT",
                                f"asset {external_id} resource {resource.external_resource_key}"
                                " has unknown role (exposed, not silently skipped)",
                            )
                        )
                    cloud_resource = upsert_cloud_resource(session, ctx.library_id, resource)
                    pair = (cloud_asset.id, cloud_resource.id)
                    if pair not in ctx.member_asset_resource_pairs:
                        ctx.member_asset_resource_pairs.add(pair)
                        session.add(
                            ScanAssetResource(
                                scan_id=ctx.run_id,
                                asset_id=cloud_asset.id,
                                resource_id=cloud_resource.id,
                                required=self.policy.is_required(resource.role) or (ctx.edit_policy!="original" and resource.external_resource_key.endswith(":adjusted")),
                            )
                        )

            session.add(
                ScanPage(
                    run_id=ctx.run_id,
                    page_no=page_no,
                    cursor_hash=_hash(str(page_no)),
                    next_cursor_hash=_hash(page.next_cursor),
                    item_count=len(page.assets),
                    status=page_status,
                )
            )

    # ---------- 验证与收尾 ----------

    def _validate_and_finalize(
        self,
        session_factory: sessionmaker[Session],
        ctx: ScanContext,
        on_progress: Callable[[dict], None] | None = None,
    ) -> None:
        with session_factory() as session, session.begin():
            run = session.get(ScanRun, ctx.run_id)
            run.state = transition_scan(ScanState.SCANNING, ScanState.VALIDATING).value
        _emit(on_progress, ctx, phase="validating")

        state, coverage, error = self._validate(session_factory, ctx)
        self._finalize(
            session_factory,
            ctx,
            state,
            error_code=error,
            coverage_state=coverage,
        )

    def _validate(
        self, session_factory: sessionmaker[Session], ctx: ScanContext
    ) -> tuple[ScanState, str | None, str | None]:
        """验证并写入计数字段。全部计算在事务内完成，避免 detached 访问。"""
        with session_factory() as session, session.begin():
            run = session.get(ScanRun, ctx.run_id)
            pages = session.scalars(
                select(ScanPage).where(ScanPage.run_id == ctx.run_id).order_by(ScanPage.page_no)
            ).all()
            run.page_count = len(pages)
            run.duplicate_count = ctx.duplicate_count
            unique = _count_unique_assets(session, ctx.run_id)
            run.observed_unique_count = unique
            run.expected_asset_count = ctx.expected_total  # 可能 None（云端未提供）
            run.terminal_observed = len(pages) > 0 and pages[-1].next_cursor_hash == _hash(None)
            run.manifest_digest = _manifest_digest(session, ctx.run_id)

            # 云端计数对比：数量一致不能证明集合相同，仅作异常信号（spec §6.5）；
            # 计数不一致记为 fatal，阻断 COMPLETE。
            # 多路由时云端计数按路由求和（同资产在多路由重复出现），需加上跨路由重复数
            expected = ctx.expected_total
            if expected is not None and unique + ctx.cross_route_duplicate_count != expected:
                ctx.problems.append(
                    ScanProblem(
                        PROBLEM_FATAL,
                        "COUNT_MISMATCH",
                        f"cloud total {expected} != observed unique {unique}",
                    )
                )

            if ctx.has_fatal_problems():
                return ScanState.INCOMPLETE, "UNKNOWN", None
            if run.terminal_observed:
                return ScanState.COMPLETE, "COMPLETE_OBSERVED", None
            return ScanState.INCOMPLETE, "PARTIAL", None

    def _finalize(
        self,
        session_factory: sessionmaker[Session],
        ctx: ScanContext,
        state: ScanState,
        error_code: str | None = None,
        coverage_state: str | None = None,
    ) -> None:
        with session_factory() as session, session.begin():
            run = session.get(ScanRun, ctx.run_id)
            current = ScanState(run.state)
            try:
                run.state = transition_scan(current, state).value
            except Exception:  # noqa: BLE001 —— 终态间不允许转移，但收尾必须落库
                logger.warning(
                    "scan %s: forcing state %s -> %s", ctx.run_id, current, state
                )
                run.state = state.value
            run.finished_at = datetime.now(UTC)
            run.error_code = error_code or run.error_code
            run.coverage_state = coverage_state or run.coverage_state
            if ctx.problems:
                run.error_detail = json.dumps([p.to_dict() for p in ctx.problems])
            ctx.final_state = run.state
            ctx.final_error_code = run.error_code


# ---------- 查询辅助 ----------


def _hash(value: str | None) -> str:
    if value is None:
        return "none"
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def _count_unique_assets(session: Session, run_id: int) -> int:
    return int(
        session.scalar(
            select(func.count(func.distinct(ScanAsset.asset_id))).where(ScanAsset.scan_id == run_id)
        )
        or 0
    )


def _manifest_digest(session: Session, run_id: int) -> str:
    """规范化 manifest：排序后的 (asset_id, resource_key, version, role, required) 的 SHA-256。"""
    rows = session.execute(
        select(
            CloudAsset.external_asset_id,
            CloudResource.external_resource_key,
            CloudResource.version_key,
            CloudResource.role,
            ScanAssetResource.required,
        )
        .join(ScanAsset, ScanAsset.asset_id == CloudAsset.id)
        .join(
            ScanAssetResource,
            (ScanAssetResource.asset_id == CloudAsset.id)
            & (ScanAssetResource.scan_id == ScanAsset.scan_id),
        )
        .join(CloudResource, CloudResource.id == ScanAssetResource.resource_id)
        .where(ScanAsset.scan_id == run_id)
    ).all()
    normalized = sorted(
        (r[0], r[1], r[2], r[3], bool(r[4])) for r in rows
    )
    payload = json.dumps(normalized, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def _emit(on_progress: Callable[[dict], None] | None, ctx: ScanContext, **extra) -> None:
    """统一进度事件结构（模块级辅助）；回调异常绝不影响扫描本身。"""
    if on_progress is None:
        return
    try:
        on_progress(
            {
                "scan_run_id": ctx.run_id,
                "state": ctx.final_state,
                "pages_done": ctx.pages_done,
                "observed_unique": len(ctx.observed_asset_ids),
                "duplicate_count": ctx.duplicate_count,
                "expected_total": ctx.expected_total,
                "problem_count": len(ctx.problems),
                **extra,
            }
        )
    except Exception:  # noqa: BLE001
        logger.exception("scan %s progress callback failed", ctx.run_id)
