"""Add event_key to user_trade_events (M4.1).

Additive only: one nullable string column and a unique index. NULLs are distinct in a unique index (PostgreSQL), so no backfill and
no UPDATE: every existing row keeps event_key NULL and no existing data can violate it.

Revision ID: 20261208c_add_user_trade_event_key
Revises: 20261208b_add_user_trade_arrival
"""

from alembic import op
import sqlalchemy as sa


revision = "20261208c_add_user_trade_event_key"
down_revision = "20261208b_add_user_trade_arrival"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_trade_events", sa.Column("event_key", sa.String(length=160), nullable=True))
    op.create_index("uq_user_trade_events_event_key", "user_trade_events", ["event_key"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_user_trade_events_event_key", table_name="user_trade_events")
    op.drop_column("user_trade_events", "event_key")
