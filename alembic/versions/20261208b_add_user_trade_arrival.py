"""Add arrival_price, arrival_source, arrival_at to user_trades.

Additive only: three nullable columns, no backfill. NULL = not captured (every legacy row).

Revision ID: 20261208b_add_user_trade_arrival
Revises: 20261208a_add_user_trade_market_assumed
"""

from alembic import op
import sqlalchemy as sa


revision = "20261208b_add_user_trade_arrival"
down_revision = "20261208a_add_user_trade_market_assumed"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_trades", sa.Column("arrival_price", sa.Numeric(20, 8), nullable=True))
    op.add_column("user_trades", sa.Column("arrival_source", sa.String(length=24), nullable=True))
    op.add_column("user_trades", sa.Column("arrival_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("user_trades", "arrival_at")
    op.drop_column("user_trades", "arrival_source")
    op.drop_column("user_trades", "arrival_price")
