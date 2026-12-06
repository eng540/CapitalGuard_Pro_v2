"""Add CANCELLED to recommendationstatusenum for user-trade display projections (F-76).

Additive only: a new enum value and a widened CHECK constraint. A source
recommendation is never written as CANCELLED; the value exists so the
user-trade display projection can carry the cancelled state (F-76).

Revision ID: 20261206_add_recommendation_cancelled_status
Revises: 20261205_add_source_declared_results
"""

from alembic import op
import sqlalchemy as sa


revision = "20261206_add_recommendation_cancelled_status"
down_revision = "20261205_add_source_declared_results"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        # PostgreSQL does not allow a new enum value to be used by a
        # constraint until the ALTER TYPE transaction has committed.
        with op.get_context().autocommit_block():
            op.execute("ALTER TYPE recommendationstatusenum ADD VALUE IF NOT EXISTS 'CANCELLED'")
    op.execute("ALTER TABLE recommendations DROP CONSTRAINT IF EXISTS valid_recommendation_status")
    op.execute(
        """
        ALTER TABLE recommendations
        ADD CONSTRAINT valid_recommendation_status
        CHECK (status IN ('PENDING', 'ACTIVE', 'CLOSED', 'CANCELLED'))
        """
    )


def downgrade() -> None:
    bind = op.get_bind()
    cancelled_count = bind.execute(sa.text("SELECT COUNT(*) FROM recommendations WHERE status::text = 'CANCELLED'")).scalar_one()
    if cancelled_count:
        raise RuntimeError("Cannot downgrade while CANCELLED recommendation rows exist")
    op.execute("ALTER TABLE recommendations DROP CONSTRAINT IF EXISTS valid_recommendation_status")
    op.execute(
        """
        ALTER TABLE recommendations
        ADD CONSTRAINT valid_recommendation_status
        CHECK (status IN ('PENDING', 'ACTIVE', 'CLOSED'))
        """
    )
    # PostgreSQL enum values are intentionally retained; removing them would require a risky type rewrite.
