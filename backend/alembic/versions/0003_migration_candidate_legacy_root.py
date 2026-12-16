"""add migration_candidate.legacy_root (multi-root isolation)

Revision ID: 0003_candidate_legacy_root
Revises: 0002_expected_roles
Create Date: 2026-12-17

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003_candidate_legacy_root"
down_revision = "0002_expected_roles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    cols = {c["name"] for c in sa.inspect(conn).get_columns("migration_candidate")}
    if "legacy_root" not in cols:
        op.add_column(
            "migration_candidate",
            sa.Column("legacy_root", sa.String(length=1024), nullable=True),
        )
    # 旧行属于单 root 时代的全局候选（无 root 归属）：清空。
    # migration_candidate 是 preview 缓存表（不承载用户数据），重新 preview 幂等重建；
    # 带 NULL root 的行若保留会被 apply 的 root 校验拒绝，徒增僵尸数据。
    op.execute("DELETE FROM migration_candidate WHERE legacy_root IS NULL")


def downgrade() -> None:
    conn = op.get_bind()
    cols = {c["name"] for c in sa.inspect(conn).get_columns("migration_candidate")}
    if "legacy_root" in cols:
        op.drop_column("migration_candidate", "legacy_root")
