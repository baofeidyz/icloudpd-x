"""差异计算（spec §7）。

输入：选定的成功 scan_run + policy_version + 最低校验等级要求。
输出：确定性计划（每个必需资源一个 ReconcileResult）+ 幂等入队。

规则：
- 按云端资源身份及版本匹配本地映射，再检查【实际文件】存在性/大小/校验等级
  —— 不能只相信数据库状态（stat 磁盘为准）。
- VERIFIED 跳过下载；MISSING 创建任务；SIZE_MISMATCH/CORRUPT 保留异常原件并修复；
  VERSION_CHANGED 保留旧版本备份新版本；UNVERIFIED/AMBIGUOUS 必须校验或重下；
  LOCAL_ONLY/REMOTE_REMOVED 仅标记不删除；UNSUPPORTED 暴露原因。
- 幂等：同一扫描重复执行不产生重复活动任务（复用 TaskQueue.enqueue 的幂等性）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from backend.app.domain.enums import (
    DiffResultType,
    LocalFileState,
    ResourceRole,
    ScanState,
    VerifyLevel,
)
from backend.app.domain.policy import DEFAULT_POLICY, BackupPolicy
from backend.app.jobs.queue import TaskQueue
from backend.app.persistence.models import (
    CloudResource,
    LocalFile,
    ScanAssetResource,
    ScanRun,
    StorageRoot,
)

logger = logging.getLogger(__name__)


@dataclass
class ReconcileResult:
    resource_id: int
    external_resource_key: str
    version_key: str
    role: str
    result: DiffResultType
    detail: str = ""
    task_id: int | None = None  # 生成下载任务时的 ID


@dataclass
class ReconciliationPlan:
    scan_run_id: int
    policy_version: str
    min_verify_level: VerifyLevel
    results: list[ReconcileResult] = field(default_factory=list)
    unsupported_roles: list[str] = field(default_factory=list)
    remote_removed_resource_ids: list[int] = field(default_factory=list)
    local_only_resource_ids: list[int] = field(default_factory=list)

    @property
    def task_resource_ids(self) -> list[int]:
        return sorted({r.resource_id for r in self.results if r.task_id is not None})


class Reconciler:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        queue: TaskQueue,
        policy: BackupPolicy = DEFAULT_POLICY,
        min_verify_level: VerifyLevel = VerifyLevel.TRANSFER_VERIFIED,
        strict_mode: bool = False,  # 严格模式要求内容比对等级
    ) -> None:
        self.session_factory = session_factory
        self.queue = queue
        self.policy = policy
        self.strict = strict_mode
        self.min_level = (
            VerifyLevel.REMOTE_HASH_VERIFIED if strict_mode else min_verify_level
        )

    # ---------- 入口 ----------

    def build_plan(self, scan_run_id: int) -> ReconciliationPlan:
        """对选定扫描生成确定性计划并幂等入队。"""
        plan = ReconciliationPlan(
            scan_run_id=scan_run_id,
            policy_version=self.policy.version,
            min_verify_level=self.min_level,
        )
        with self.session_factory() as session:
            run = session.get(ScanRun, scan_run_id)
            if run is None:
                raise ValueError(f"scan run {scan_run_id} not found")
            if run.state != ScanState.COMPLETE.value:
                # 失败扫描不能生成正式计划（spec §7：v0.1 仅用通过验证的扫描）
                raise ValueError(
                    f"scan run {scan_run_id} is {run.state}, refusing to build plan"
                )

            required_resource_ids = session.scalars(
                select(ScanAssetResource.resource_id)
                .where(
                    ScanAssetResource.scan_id == scan_run_id,
                    ScanAssetResource.required.is_(True),
                )
                .distinct()
            ).all()
            plan.remote_removed_resource_ids = _find_remote_removed(session, run.library_id, scan_run_id)

            for rid in required_resource_ids:
                resource = session.get(CloudResource, rid)
                result = self._evaluate_resource(session, resource)
                if resource.role == ResourceRole.UNKNOWN.value:
                    plan.unsupported_roles.append(resource.external_resource_key)
                plan.results.append(result)

            plan.local_only_resource_ids = _find_local_only(session, scan_run_id)

        # 幂等入队（队列层保证同一资源仅一个活动任务；返回覆盖全部输入的任务 ID）
        task_resource_ids = plan.task_resource_ids
        if task_resource_ids:
            task_ids = self.queue.enqueue(task_resource_ids)
            rid_to_task = dict(zip(task_resource_ids, task_ids))
            for r in plan.results:
                if r.task_id is not None:
                    r.task_id = rid_to_task.get(r.resource_id)
        return plan

    # ---------- 单资源评估 ----------

    def _evaluate_resource(self, session: Session, resource: CloudResource) -> ReconcileResult:
        base = dict(
            resource_id=resource.id,
            external_resource_key=resource.external_resource_key,
            version_key=resource.version_key,
            role=resource.role,
        )
        if resource.role == ResourceRole.UNKNOWN.value:
            return ReconcileResult(**base, result=DiffResultType.UNSUPPORTED, detail="unknown role")

        local_files = session.scalars(
            select(LocalFile).where(LocalFile.resource_id == resource.id)
        ).all()
        active_files = [f for f in local_files if f.state == LocalFileState.ACTIVE.value]

        if not active_files:
            # VERSION_CHANGED：同 key/role 的其他版本已有本地文件 → 保留旧版本、备份新版本
            sibling = session.scalars(
                select(LocalFile.id)
                .join(CloudResource, CloudResource.id == LocalFile.resource_id)
                .where(
                    CloudResource.library_id == resource.library_id,
                    CloudResource.external_resource_key == resource.external_resource_key,
                    CloudResource.role == resource.role,
                    CloudResource.version_key != resource.version_key,
                    LocalFile.state == LocalFileState.ACTIVE.value,
                )
                .limit(1)
            ).first()
            if sibling is not None:
                return ReconcileResult(
                    **base, result=DiffResultType.VERSION_CHANGED,
                    detail="new cloud version; existing version kept",
                    task_id=resource.id,
                )
            return ReconcileResult(**base, result=DiffResultType.MISSING, task_id=resource.id)

        # 磁盘实际状态核验（不信任 DB）
        for f in active_files:
            if not _file_exists_on_disk(session, f):
                return ReconcileResult(
                    **base, result=DiffResultType.MISSING, detail=f"db says {f.verify_level} but file gone",
                    task_id=resource.id,
                )

        # 大小核对优先于校验等级：等级再高，大小不符即不可信（不信任 DB）
        mismatched = [
            f
            for f in active_files
            if resource.expected_size is not None and f.size_bytes is not None
            and f.size_bytes != resource.expected_size
        ]
        if mismatched:
            return ReconcileResult(
                **base, result=DiffResultType.SIZE_MISMATCH,
                detail=f"local size {mismatched[0].size_bytes} != cloud {resource.expected_size}",
                task_id=resource.id,
            )

        verified_files = [
            f
            for f in active_files
            if VerifyLevel.strength(VerifyLevel(f.verify_level)) >= VerifyLevel.strength(self.min_level)
        ]
        if verified_files:
            # 有达到策略等级的文件 → VERIFIED（多版本历史保留不影响当前结论）
            return ReconcileResult(**base, result=DiffResultType.VERIFIED)

        corrupt = [f for f in active_files if f.verify_level == VerifyLevel.CORRUPT.value]
        if corrupt:
            return ReconcileResult(
                **base, result=DiffResultType.CORRUPT,
                detail="existing file corrupt; quarantined original kept", task_id=resource.id,
            )

        if self.min_level is VerifyLevel.REMOTE_HASH_VERIFIED and resource.checksum_verified_semantics is False:
            return ReconcileResult(
                **base, result=DiffResultType.UNVERIFIED,
                detail="strict mode: cloud checksum semantics unverified",
                task_id=resource.id,
            )

        # 本地索引命中、等待后台哈希核验的文件：文件在盘上且大小与云端一致（上方已核对），
        # 不排队下载（否则历史文件被整批重下）。核验失败由 scrub 隔离并生成修复任务。
        if all(
            f.verify_level == VerifyLevel.SIZE_MATCH.value and f.sha256 is None
            for f in active_files
        ):
            return ReconcileResult(
                **base, result=DiffResultType.UNVERIFIED,
                detail="name+size matched local file pending background verification",
            )

        return ReconcileResult(
            **base, result=DiffResultType.UNVERIFIED,
            detail=f"verify level {[f.verify_level for f in active_files]} below {self.min_level.value}",
            task_id=resource.id,
        )


# ---------- 辅助 ----------


def _file_exists_on_disk(session: Session, local_file: LocalFile) -> bool:
    root = session.get(StorageRoot, local_file.storage_root_id)
    if root is None:
        return False
    path = Path(root.root_path) / local_file.relative_path
    try:
        stat = path.stat()
    except OSError:
        return False
    if local_file.size_bytes is not None and stat.st_size != local_file.size_bytes:
        return False
    return True


def _find_remote_removed(session: Session, library_id: int, scan_run_id: int) -> list[int]:
    """历史备份过、但当前成功扫描不再包含的必需资源 → 仅标记（T17）。

    资源集按 library 作用域过滤（多账号隔离，审计主题 B1）：其他账号/库的
    本地文件绝不进入本库的远端删除判定——否则账号 A 重扫会把账号 B 的
    已备份资源误标 REMOTE_REMOVED（数据安全级）。
    """
    current_ids = set(
        session.scalars(
            select(ScanAssetResource.resource_id).where(
                ScanAssetResource.scan_id == scan_run_id
            )
        ).all()
    )
    local_resource_ids = set(
        session.scalars(
            select(LocalFile.resource_id)
            .join(CloudResource, CloudResource.id == LocalFile.resource_id)
            .where(CloudResource.library_id == library_id)
            .distinct()
        ).all()
    )
    # 历史见过的资源（任意旧扫描成员）∩ 有本地文件 ∖ 当前扫描
    return sorted(local_resource_ids - current_ids)


def _find_local_only(session: Session, scan_run_id: int) -> list[int]:
    """本地有文件但未与任何云端资源映射 → 仅标记，不删除。"""
    unbound = session.scalars(
        select(LocalFile.id).where(LocalFile.resource_id.is_(None))
    ).all()
    return unbound
