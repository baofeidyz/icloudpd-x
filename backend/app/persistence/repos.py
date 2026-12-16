"""仓储函数 —— 集中封装 upsert 与身份解析（幂等，spec §7）。

约定：函数接收处于事务中的 Session，调用方负责事务边界（短事务）。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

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
