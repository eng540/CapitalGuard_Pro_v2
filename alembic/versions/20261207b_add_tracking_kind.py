"""Add tracking_kind to user_trades.

Additive only: one nullable string column. NULL means PERSONAL (every existing row), so no row changes meaning and
there is no backfill. Nothing writes 'WATCH' in this revision; portfolio queries already exclude it.

Revision ID: 20261207b_add_tracking_kind
Revises: 20261207_add_leverage_x
"""

from alembic import op
import sqlalchemy as sa


revision = "20261207b_add_tracking_kind"
down_revision = "20261207_add_leverage_x"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_trades", sa.Column("tracking_kind", sa.String(length=16), nullable=True))


def downgrade() -> None:
    op.drop_column("user_trades", "tracking_kind")
