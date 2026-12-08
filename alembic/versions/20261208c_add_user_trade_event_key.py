"""Add event_key to user_trade_events (M4.1).

Additive only: one nullable string column and a unique index. NULLs are distinct in a unique index (PostgreSQL), so no
backfill and no UPDATE: every existing row keeps event_key NULL and no existing data can violate it.

Migration safety (choice stated): a plain CREATE INDEX blocks writes on user_trade_events while it builds. The index is
therefore built CONCURRENTLY, outside the migration transaction (autocommit block), so inserts keep flowing. ADD COLUMN
of a nullable column with no default is a metadata-only change and stays in the transaction. A failed concurrent build can
leave an INVALID index behind, so the block first drops any leftover of that name (instant, and a no-op on the first run)
and then builds it. That makes the INDEX half re-runnable; the ADD COLUMN half is not (the column already exists after a failed build, so a plain rerun stops at add_column: see RUNBOOK.md for the one-step recovery). Other dialects (the SQLite tests) build it plainly.

Revision ID: 20261208c_add_user_trade_event_key
Revises: 20261208b_add_user_trade_arrival
"""

from alembic import op
import sqlalchemy as sa


revision = "20261208c_add_user_trade_event_key"
down_revision = "20261208b_add_user_trade_arrival"
branch_labels = None
depends_on = None

INDEX = "uq_user_trade_events_event_key"


def upgrade() -> None:
    op.add_column("user_trade_events", sa.Column("event_key", sa.String(length=160), nullable=True))
    if op.get_bind().dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute(f"DROP INDEX IF EXISTS {INDEX}")
            op.execute(f"CREATE UNIQUE INDEX CONCURRENTLY {INDEX} ON user_trade_events (event_key)")
    else:
        op.create_index(INDEX, "user_trade_events", ["event_key"], unique=True)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")
    else:
        op.drop_index(INDEX, table_name="user_trade_events")
    op.drop_column("user_trade_events", "event_key")
