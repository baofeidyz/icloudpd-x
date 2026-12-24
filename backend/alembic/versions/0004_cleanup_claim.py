"""Prevent replay against a snapshot after a cloud cleanup attempt."""

from alembic import op

from backend.app.persistence.models import CleanupClaim

revision = "0004_cleanup_claim"
down_revision = "0003_candidate_legacy_root"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0001 uses current metadata on fresh installs.
    CleanupClaim.__table__.create(bind=op.get_bind(), checkfirst=True)


def downgrade() -> None:
    CleanupClaim.__table__.drop(bind=op.get_bind(), checkfirst=True)
