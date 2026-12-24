"""Incremental checkpoints and persistent verification reports."""

from alembic import op

from backend.app.persistence.models import (
    EditCommit,
    LibraryCursor,
    UneditedAsset,
    VerificationFinding,
    VerificationRun,
)

revision = "0005_incremental_reports"
down_revision = "0004_cleanup_claim"
branch_labels = depends_on = None

tables = (EditCommit, UneditedAsset, LibraryCursor, VerificationRun, VerificationFinding)


def upgrade() -> None:
    for model in tables:
        model.__table__.create(bind=op.get_bind(), checkfirst=True)


def downgrade() -> None:
    for model in reversed(tables):
        model.__table__.drop(bind=op.get_bind(), checkfirst=True)
