"""Add source_declared_results (additive new table, audit P1-3). Nothing existing is altered or deleted.

Revision ID: 20261205_add_source_declared_results
Revises: 20261204_add_user_trade_weighted_pnl
"""
from alembic import op
import sqlalchemy as sa

revision = "20261205_add_source_declared_results"
down_revision = "20261204_add_user_trade_weighted_pnl"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "source_declared_results",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_trade_id", sa.Integer(), sa.ForeignKey("user_trades.id", ondelete="CASCADE"), nullable=False),
        sa.Column("exit_price", sa.Numeric(30, 10), nullable=True),
        sa.Column("return_pct", sa.Numeric(12, 4), nullable=True),
        sa.Column("duration_seconds", sa.Integer(), nullable=True),
        sa.Column("closed_by", sa.String(16), nullable=True),
        sa.Column("declared_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("note", sa.String(500), nullable=True),
    )
    op.create_index("ix_source_declared_results_user_trade_id", "source_declared_results", ["user_trade_id"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_source_declared_results_user_trade_id", table_name="source_declared_results")
    op.drop_table("source_declared_results")
