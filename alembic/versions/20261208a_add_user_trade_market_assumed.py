"""Add market_assumed to user_trades.

Additive only: one nullable boolean. NULL means a legacy row; no backfill.

Revision ID: 20261208a_add_user_trade_market_assumed
Revises: 20261207c_add_user_trade_market
"""

from alembic import op
import sqlalchemy as sa


revision = "20261208a_add_user_trade_market_assumed"
down_revision = "20261207c_add_user_trade_market"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_trades", sa.Column("market_assumed", sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column("user_trades", "market_assumed")
