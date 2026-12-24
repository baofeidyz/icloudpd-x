"""SQLAlchemy 模型 —— 对应 spec §5 逻辑 schema。

约定：
- 主键为内部整数自增；外部身份一律走复合 UNIQUE 约束。
- 时间统一 UTC（UTCDateTime()，SQLite 存 ISO 字符串）。
- 大小一律整数 bytes；未知为 NULL，绝不与 0 混淆。
- 枚举值以字符串存储（见 backend/app/domain/enums.py），只增不改。
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

ACTIVE_TASK_STATES = (
    "PENDING",
    "DOWNLOADING",
    "VERIFYING",
    "RETRY_WAIT",
    "AUTH_REQUIRED",
)


class Base(DeclarativeBase):
    pass


class UTCDateTime(TypeDecorator):
    """SQLite 不保留时区 —— 统一：写入时补 UTC，读出时恢复 tz-aware。"""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):  # noqa: ANN001, D102
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value

    def process_result_value(self, value, dialect):  # noqa: ANN001, D102
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value


def utcnow() -> datetime:

    return datetime.now(UTC)


class Account(Base):
    __tablename__ = "account"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # 对 Apple 账户标识做单向摘要后的不透明键，禁止存明文账户名/密码
    opaque_account_key: Mapped[str] = mapped_column(String(128), unique=True)
    display_name: Mapped[str | None] = mapped_column(String(255))
    auth_state: Mapped[str] = mapped_column(String(32), default="NOT_CONFIGURED")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=func.now())


class Library(Base):
    __tablename__ = "library"
    __table_args__ = (UniqueConstraint("account_id", "external_library_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("account.id"), index=True)
    external_library_id: Mapped[str] = mapped_column(String(255))
    # personal / shared_album / shared_library / hidden / recently_deleted / unknown
    scope: Mapped[str] = mapped_column(String(64), default="personal")


class ScanRun(Base):
    __tablename__ = "scan_run"
    __table_args__ = (
        Index("ix_scan_run_library_state", "library_id", "state"),
        Index("ix_scan_run_started", "started_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    library_id: Mapped[int] = mapped_column(ForeignKey("library.id"), index=True)
    policy_version: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(32), default="CREATED")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    expected_asset_count: Mapped[int | None] = mapped_column(Integer)  # 云端计数，可能缺失
    observed_unique_count: Mapped[int | None] = mapped_column(Integer)
    page_count: Mapped[int | None] = mapped_column(Integer)
    duplicate_count: Mapped[int | None] = mapped_column(Integer)
    terminal_observed: Mapped[bool | None] = mapped_column(Boolean)
    coverage_state: Mapped[str | None] = mapped_column(String(32))
    manifest_digest: Mapped[str | None] = mapped_column(String(128))
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_detail: Mapped[str | None] = mapped_column(Text)
    previous_run_id: Mapped[int | None] = mapped_column(ForeignKey("scan_run.id"))


class ScanPage(Base):
    __tablename__ = "scan_page"
    __table_args__ = (UniqueConstraint("run_id", "page_no"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("scan_run.id"), index=True)
    page_no: Mapped[int] = mapped_column(Integer)
    cursor_hash: Mapped[str | None] = mapped_column(String(128))
    next_cursor_hash: Mapped[str | None] = mapped_column(String(128))
    item_count: Mapped[int | None] = mapped_column(Integer)
    response_digest: Mapped[str | None] = mapped_column(String(128))
    # OK / DUPLICATE_ITEMS / EMPTY_UNEXPECTED / ERROR
    status: Mapped[str] = mapped_column(String(32), default="OK")


class CloudAsset(Base):
    __tablename__ = "cloud_asset"
    __table_args__ = (UniqueConstraint("library_id", "external_asset_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    library_id: Mapped[int] = mapped_column(ForeignKey("library.id"), index=True)
    external_asset_id: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=func.now())
    media_type: Mapped[str] = mapped_column(String(32), default="unknown")
    expected_roles_json: Mapped[str | None] = mapped_column(Text)  # 上游期望组件角色（T04）
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=func.now())


class CloudResource(Base):
    __tablename__ = "cloud_resource"
    __table_args__ = (
        UniqueConstraint("library_id", "external_resource_key", "version_key", "role"),
        Index("ix_cloud_resource_lib_key", "library_id", "external_resource_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    library_id: Mapped[int] = mapped_column(ForeignKey("library.id"), index=True)
    external_resource_key: Mapped[str] = mapped_column(String(255))
    # 上游稳定版本标识；缺失时为标注 inference= 前缀的推断键
    version_key: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(64))
    original_filename: Mapped[str | None] = mapped_column(String(512))
    expected_size: Mapped[int | None] = mapped_column(Integer)
    checksum_algorithm: Mapped[str | None] = mapped_column(String(64))
    checksum_value: Mapped[str | None] = mapped_column(String(255))
    # Legacy column: nothing compares a cloud checksum any more, so it stays False.
    checksum_verified_semantics: Mapped[bool] = mapped_column(Boolean, default=False)
    metadata_json: Mapped[str | None] = mapped_column(Text)


class ScanAsset(Base):
    """扫描成员关系：本次扫描观察到的 Asset 集合（不可变清单的成员表）。"""

    __tablename__ = "scan_asset"
    __table_args__ = (
        Index("ix_scan_asset_asset", "asset_id"),
    )

    scan_id: Mapped[int] = mapped_column(ForeignKey("scan_run.id"), primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("cloud_asset.id"), primary_key=True)


class ScanAssetResource(Base):
    """扫描时的版本集合快照：required 标记该资源按策略是否为必需。"""

    __tablename__ = "scan_asset_resource"
    __table_args__ = (
        Index("ix_sar_resource", "resource_id"),
    )

    scan_id: Mapped[int] = mapped_column(ForeignKey("scan_run.id"), primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("cloud_asset.id"), primary_key=True)
    resource_id: Mapped[int] = mapped_column(ForeignKey("cloud_resource.id"), primary_key=True)
    required: Mapped[bool] = mapped_column(Boolean, default=True)


class StorageRoot(Base):
    __tablename__ = "storage_root"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    label: Mapped[str] = mapped_column(String(64))
    root_path: Mapped[str] = mapped_column(String(1024))
    writable: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=func.now())


class LocalFile(Base):
    __tablename__ = "local_file"
    __table_args__ = (
        # 同一根目录内路径唯一；资源允许历史备份（多版本多文件）
        UniqueConstraint("storage_root_id", "relative_path"),
        Index("ix_local_file_resource", "resource_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    resource_id: Mapped[int] = mapped_column(ForeignKey("cloud_resource.id"), index=True)
    storage_root_id: Mapped[int] = mapped_column(ForeignKey("storage_root.id"))
    relative_path: Mapped[str] = mapped_column(String(1024))
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    sha256: Mapped[str | None] = mapped_column(String(64))
    verify_level: Mapped[str] = mapped_column(String(32), default="UNVERIFIED")
    state: Mapped[str] = mapped_column(String(32), default="ACTIVE")
    verified_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    mtime_ns: Mapped[int | None] = mapped_column(Integer)


class SyncTask(Base):
    __tablename__ = "sync_task"
    __table_args__ = (
        # 同一资源仅一个活动任务（部分唯一索引，SQLite 支持）
        Index(
            "uq_sync_task_active_resource",
            "resource_id",
            unique=True,
            sqlite_where=text(
                "state IN ('PENDING','DOWNLOADING','VERIFYING','RETRY_WAIT','AUTH_REQUIRED')"
            ),
        ),
        Index("ix_sync_task_state", "state"),
        Index("ix_sync_task_next_attempt", "next_attempt_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    resource_id: Mapped[int] = mapped_column(ForeignKey("cloud_resource.id"), index=True)
    state: Mapped[str] = mapped_column(String(32), default="PENDING")
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), index=True)
    lease_until: Mapped[datetime | None] = mapped_column(UTCDateTime())
    lease_token: Mapped[str | None] = mapped_column(String(64))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    last_error_message: Mapped[str | None] = mapped_column(Text)
    bytes_downloaded: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), server_default=func.now(), onupdate=func.now()
    )


class TaskAttempt(Base):
    __tablename__ = "task_attempt"
    __table_args__ = (
        UniqueConstraint("task_id", "attempt_no"),
        Index("ix_task_attempt_task", "task_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("sync_task.id"), index=True)
    attempt_no: Mapped[int] = mapped_column(Integer)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=func.now())
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # COMPLETED / FAILED / INTERRUPTED / CANCELLED
    outcome: Mapped[str | None] = mapped_column(String(32))
    http_status: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(64))
    bytes_written: Mapped[int | None] = mapped_column(Integer)


class MigrationCandidate(Base):
    __tablename__ = "migration_candidate"
    __table_args__ = (
        Index("ix_migration_candidate_state", "state"),
        Index("ix_migration_candidate_root", "legacy_root"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    resource_id: Mapped[int | None] = mapped_column(ForeignKey("cloud_resource.id"), index=True)
    # 旧目录根（多 legacy root 隔离，审计主题 B4）：候选作用域 = (legacy_root, relative_path)
    legacy_root: Mapped[str | None] = mapped_column(String(1024))
    relative_path: Mapped[str] = mapped_column(String(1024))
    match_level: Mapped[str] = mapped_column(String(32))
    state: Mapped[str] = mapped_column(String(32), default="DISCOVERED")
    reason: Mapped[str | None] = mapped_column(Text)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), server_default=func.now(), onupdate=func.now()
    )


class CleanupClaim(Base):
    """One cloud removal attempt per snapshot/asset, including lost responses."""

    __tablename__ = "cleanup_claim"
    scan_id: Mapped[int] = mapped_column(
        ForeignKey("scan_run.id", ondelete="CASCADE"), primary_key=True
    )
    asset_id: Mapped[int] = mapped_column(ForeignKey("cloud_asset.id"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=func.now())


class VerificationRun(Base):
    __tablename__ = "verification_run"
    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str]
    state: Mapped[str]
    summary: Mapped[str] = mapped_column(Text)


class VerificationFinding(Base):
    __tablename__ = "verification_finding"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("verification_run.id"), index=True)
    account_id: Mapped[int]
    kind: Mapped[str]
    relative_path: Mapped[str]
    quarantine: Mapped[str | None]
    task_id: Mapped[int | None]


class LibraryCursor(Base):
    __tablename__ = "library_cursor"
    library_id: Mapped[int] = mapped_column(ForeignKey("library.id"), primary_key=True)
    run_id: Mapped[int]
    scope_hash: Mapped[str]
    token_ref: Mapped[str]
    checked_at: Mapped[datetime] = mapped_column(UTCDateTime())
    full_at: Mapped[datetime] = mapped_column(UTCDateTime())
    mode: Mapped[str]
    changes: Mapped[int]


class EditCommit(Base):
    """Only files with a completed commit are eligible for in-place replacement."""

    __tablename__ = "edit_commit"
    id: Mapped[int] = mapped_column(primary_key=True)
    root_id: Mapped[int]
    resource_id: Mapped[int] = mapped_column(index=True)
    relative_path: Mapped[str]
    digest: Mapped[str]
    size: Mapped[int]
    old_id: Mapped[int | None]
    archive: Mapped[str | None]
    state: Mapped[str]


class UneditedAsset(Base):
    """Only affirmative render-state evidence permits reversible retirement."""

    __tablename__ = "unedited_asset"
    scan_id: Mapped[int] = mapped_column(
        ForeignKey("scan_run.id", ondelete="CASCADE"), primary_key=True
    )
    asset_id: Mapped[int] = mapped_column(ForeignKey("cloud_asset.id"), primary_key=True)
