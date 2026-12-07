"""Add leverage_x to recommendations and user_trades.

Additive only: one nullable integer column per table. Leverage is optional and
Futures-only; Spot records and all legacy rows stay NULL. No backfill: the
notes-text leverage reading remains a display fallback, never a stored value.

Revision ID: 20261207_add_leverage_x
Revises: 20261207_add_plans_and_caps
"""

from alembic import op
import sqlalchemy as sa


revision = "20261207_add_leverage_x"
down_revision = "20261207_add_plans_and_caps"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("recommendations", sa.Column("leverage_x", sa.Integer(), nullable=True))
    op.add_column("user_trades", sa.Column("leverage_x", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("user_trades", "leverage_x")
    op.drop_column("recommendations", "leverage_x")
