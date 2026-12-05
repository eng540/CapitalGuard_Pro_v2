"""Add last_exit_pnl_percentage and pnl_basis to user_trades (additive, nullable; D2 option A, owner 57319353).

Old rows keep NULL pnl_basis = legacy (LEGACY_NO_EXITS): their stored pnl_percentage is never recomputed.

Revision ID: 20261204_add_user_trade_weighted_pnl
Revises: 20261201_add_chart_levels_records
"""
from alembic import op
import sqlalchemy as sa

revision = "20261204_add_user_trade_weighted_pnl"
down_revision = "20261201_add_chart_levels_records"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_trades", sa.Column("last_exit_pnl_percentage", sa.Numeric(10, 4), nullable=True))
    op.add_column("user_trades", sa.Column("pnl_basis", sa.String(24), nullable=True))


def downgrade() -> None:
    op.drop_column("user_trades", "pnl_basis")
    op.drop_column("user_trades", "last_exit_pnl_percentage")
