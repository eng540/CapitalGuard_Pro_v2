"""Add market to user_trades.

Additive only: one nullable string column. NULL means a legacy row (tracked as Futures, as before); no backfill.

Revision ID: 20261207c_add_user_trade_market
Revises: 20261207b_add_tracking_kind
"""

from alembic import op
import sqlalchemy as sa


revision = "20261207c_add_user_trade_market"
down_revision = "20261207b_add_tracking_kind"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_trades", sa.Column("market", sa.String(length=16), nullable=True))


def downgrade() -> None:
    op.drop_column("user_trades", "market")
