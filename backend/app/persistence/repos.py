"""仓储函数 —— 集中封装 upsert 与身份解析（幂等，spec §7）。

约定：函数接收处于事务中的 Session，调用方负责事务边界（短事务）。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from backend.app.domain.completion import CompletionInputs

from backend.app.domain.dtos import AssetDTO, ResourceDTO
from backend.app.domain.identity import normalize_external_asset_id
from backend.app.persistence.models import (
    CloudAsset,
    CloudResource,
    Library,
)


def get_or_create_library(
    session: Session, account_id: int, external_library_id: str, scope: str = "personal"
) -> Library:
    library = session.scalars(
        select(Library).where(
            Library.account_id == account_id,
            Library.external_library_id == external_library_id,
        )
    ).first()
    if library is None:
        library = Library(
            account_id=account_id,
            external_library_id=external_library_id,
            scope=scope,
        )
        session.add(library)
        session.flush()
    return library


def upsert_cloud_asset(session: Session, library_id: int, asset: AssetDTO) -> CloudAsset:
    """按 (library_id, external_asset_id) 幂等 upsert。不删除既有记录。"""
    import json

    external_id = normalize_external_asset_id(asset.external_asset_id)
    now = datetime.now(UTC)
    expected_json = (
        json.dumps(sorted(asset.expected_resource_roles)) if asset.expected_resource_roles else None
    )
    record = session.scalars(
        select(CloudAsset).where(
            CloudAsset.library_id == library_id,
            CloudAsset.external_asset_id == external_id,
        )
    ).first()
    if record is None:
        record = CloudAsset(
            library_id=library_id,
            external_asset_id=external_id,
            media_type=asset.media_type.value,
            expected_roles_json=expected_json,
            created_at=now,
            last_seen_at=now,
        )
        session.add(record)
    else:
        record.media_type = asset.media_type.value
        record.expected_roles_json = expected_json or record.expected_roles_json
        record.last_seen_at = now
    session.flush()
    return record


def upsert_cloud_resource(
    session: Session, library_id: int, resource: ResourceDTO
) -> CloudResource:
    """按 (library_id, key, version, role) 幂等 upsert。

    身份字段（key/version/role）不因重新扫描而改变；
    元数据（filename/size/checksum）按最新观察刷新。
    """
    record = session.scalars(
        select(CloudResource).where(
            CloudResource.library_id == library_id,
            CloudResource.external_resource_key == resource.external_resource_key,
            CloudResource.version_key == resource.version_key,
            CloudResource.role == resource.role.value,
        )
    ).first()
    if record is None:
        record = CloudResource(
            library_id=library_id,
            external_resource_key=resource.external_resource_key,
            version_key=resource.version_key,
            role=resource.role.value,
            original_filename=resource.original_filename,
            expected_size=resource.expected_size,
            checksum_algorithm=resource.checksum.algorithm if resource.checksum else None,
            checksum_value=resource.checksum.value if resource.checksum else None,
            checksum_verified_semantics=(
                resource.checksum.verified_semantics if resource.checksum else False
            ),
            metadata_json=json.dumps(resource.metadata) if resource.metadata else None,
        )
        session.add(record)
    else:
        record.original_filename = resource.original_filename
        record.expected_size = resource.expected_size
        # 下载 URL 等元数据按最新观察刷新（URL 为临时地址，重扫即更新）
        if resource.metadata:
            record.metadata_json = json.dumps(resource.metadata)
        if resource.checksum:
            record.checksum_algorithm = resource.checksum.algorithm
            record.checksum_value = resource.checksum.value
            record.checksum_verified_semantics = resource.checksum.verified_semantics
    session.flush()
    return record


def get_resource(session: Session, resource_id: int) -> CloudResource | None:
    return session.get(CloudResource, resource_id)


def resource_metadata_json(record: CloudResource) -> dict[str, Any]:
    import json

    return json.loads(record.metadata_json) if record.metadata_json else {}


# ---------- 完成判定查询层（spec §11） ----------
# 判定纯函数在 domain/completion.py（零框架 import）；本层只负责把 SQL 产物
# 组装为 CompletionInputs 纯数据。目标集查询经 ScanAssetResource join/distinct
# 子查询而非 IN 展开（SQLite 32766 绑定参数上限，见 multi-account change）。


def load_completion_inputs(
    session: Session,
    scan_run_id: int,
    confirmation_run_id: int | None = None,
) -> CompletionInputs | None:  # noqa: F821 —— TYPE_CHECKING 延迟导入
    """装载一次完成判定所需的全部查询产物；scan run 不存在 → None。"""
    from backend.app.domain.completion import CompletionInputs
    from backend.app.domain.enums import ScanState
    from backend.app.persistence.models import (
        CloudAsset,
        CloudResource,
        LocalFile,
        ScanAssetResource,
        ScanRun,
        SyncTask,
    )

    run = session.get(ScanRun, scan_run_id)
    if run is None:
        return None

    inputs = CompletionInputs(
        scan_found=True,
        scan_state=run.state,
        coverage_state=run.coverage_state,
        terminal_observed=run.terminal_observed,
        scan_error_code=run.error_code,
        observed_unique_count=run.observed_unique_count,
        scan_finished_at=run.finished_at,
        manifest_digest=run.manifest_digest,
    )

    if confirmation_run_id is not None:
        conf = session.get(ScanRun, confirmation_run_id)
        inputs.confirmation_matches = bool(
            conf
            and conf.state == ScanState.COMPLETE.value
            and conf.manifest_digest
            and conf.manifest_digest == run.manifest_digest
        )

    # 目标集（asset_id, resource_id, required）
    inputs.sar_rows = [
        (row[0], row[1], bool(row[2]))
        for row in session.execute(
            select(
                ScanAssetResource.asset_id,
                ScanAssetResource.resource_id,
                ScanAssetResource.required,
            ).where(ScanAssetResource.scan_id == run.id)
        ).all()
    ]

    # 必需资产的期望组件（join + distinct，不做 IN 展开）
    inputs.asset_rows = list(
        session.execute(
            select(CloudAsset.id, CloudAsset.external_asset_id, CloudAsset.expected_roles_json)
            .join(ScanAssetResource, ScanAssetResource.asset_id == CloudAsset.id)
            .where(
                ScanAssetResource.scan_id == run.id,
                ScanAssetResource.required.is_(True),
            )
            .distinct()
        ).all()
    )

    # 角色映射（全部目标行，含非必需——与拆分前口径一致）
    inputs.role_rows = list(
        session.execute(
            select(CloudResource.id, CloudResource.role)
            .join(ScanAssetResource, ScanAssetResource.resource_id == CloudResource.id)
            .where(ScanAssetResource.scan_id == run.id)
            .distinct()
        ).all()
    )

    # 本地校验状态（join 必需目标集子查询，不做 IN 展开）
    scope = (
        select(ScanAssetResource.resource_id)
        .where(
            ScanAssetResource.scan_id == run.id,
            ScanAssetResource.required.is_(True),
        )
        .distinct()
        .subquery()
    )
    inputs.local_rows = [
        (row[0], row[1], row[2])
        for row in session.execute(
            select(LocalFile.resource_id, LocalFile.verify_level, LocalFile.state)
            .join(scope, scope.c.resource_id == LocalFile.resource_id)
        ).all()
    ]

    # 字节进度：两条批量查询经 scan_asset_resource 关联（常量次查询）
    inputs.expected_sizes = dict(
        session.execute(
            select(CloudResource.id, CloudResource.expected_size)
            .join(ScanAssetResource, ScanAssetResource.resource_id == CloudResource.id)
            .where(ScanAssetResource.scan_id == run.id, ScanAssetResource.required.is_(True))
        ).all()
    )
    local_byte_rows = session.execute(
        select(LocalFile.resource_id, func.sum(LocalFile.size_bytes))
        .join(ScanAssetResource, ScanAssetResource.resource_id == LocalFile.resource_id)
        .where(
            ScanAssetResource.scan_id == run.id,
            ScanAssetResource.required.is_(True),
            LocalFile.state == "ACTIVE",
        )
        .group_by(LocalFile.resource_id)
    ).all()
    inputs.local_bytes = {rid: int(total or 0) for rid, total in local_byte_rows}

    # 任务面：join 必需目标集子查询（不展开 IN）
    inputs.task_state_counts = list(
        session.execute(
            select(SyncTask.state, func.count())
            .join(scope, scope.c.resource_id == SyncTask.resource_id)
            .group_by(SyncTask.state)
        ).all()
    )
    return inputs
