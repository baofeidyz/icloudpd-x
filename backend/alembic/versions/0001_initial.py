"""initial schema

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-07

初始 schema 直接由 Base.metadata 建立（spec §5 逻辑 schema 的完整实现）。
后续迁移使用 autogenerate + render_as_batch。
"""

from __future__ import annotations

import sys
from pathlib import Path

from alembic import op

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from backend.app.persistence.models import Base  # noqa: E402

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    Base.metadata.create_all(bind=op.get_bind())


def downgrade() -> None:
    Base.metadata.drop_all(bind=op.get_bind())
