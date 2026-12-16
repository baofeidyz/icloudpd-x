"""add cloud_asset.expected_roles_json

Revision ID: 0002_expected_roles
Revises: 0001_initial
Create Date: 2026-12-07

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_expected_roles"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0001 依赖当前 Base.metadata 建表，可能已含该列 —— 幂等处理
    conn = op.get_bind()
    cols = {c["name"] for c in sa.inspect(conn).get_columns("cloud_asset")}
    if "expected_roles_json" not in cols:
        op.add_column("cloud_asset", sa.Column("expected_roles_json", sa.Text(), nullable=True))


def downgrade() -> None:
    conn = op.get_bind()
    cols = {c["name"] for c in sa.inspect(conn).get_columns("cloud_asset")}
    if "expected_roles_json" in cols:
        op.drop_column("cloud_asset", "expected_roles_json")
