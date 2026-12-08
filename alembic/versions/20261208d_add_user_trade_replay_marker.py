"""Add replay_marker_at to user_trades (M4.2).

Additive only: one nullable timestamp column (metadata-only ADD COLUMN, no default, no rewrite, no index, no lock beyond a
brief catalog change). NULL means never replayed (every existing row): no backfill, no UPDATE. Nothing writes it in this
revision.

Revision ID: 20261208d_add_user_trade_replay_marker
Revises: 20261208c_add_user_trade_event_key
"""

from alembic import op
import sqlalchemy as sa


revision = "20261208d_add_user_trade_replay_marker"
down_revision = "20261208c_add_user_trade_event_key"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_trades", sa.Column("replay_marker_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("user_trades", "replay_marker_at")
