"""Resource batch 2026-12-28: indexes for the periodic scans.

The outbox maintenance sweep (every 15s) filters publication_deliveries
by operation+status ordered by id, and stale-PROCESSING recovery by
status+updated_at; the readiness receipt counters filter
historical_forward_receipts by validation_status+created_at. Without
these, each scan walks a ledger that only grows. Indexes only — no
data is deleted or rewritten.

Migration safety (same pattern as 20261208c): entrypoint runs
``alembic upgrade head`` before the app starts, and a plain
CREATE INDEX blocks writes on publication_deliveries and
historical_forward_receipts while it builds. On PostgreSQL each
index is therefore built CONCURRENTLY, outside the migration
transaction (autocommit block), so writes keep flowing. A failed
concurrent build can leave an INVALID index behind, so each block
first drops any leftover of that name (instant, and a no-op on the
first run) and then builds it, which makes the upgrade re-runnable.
Other dialects (the SQLite tests) build them plainly.
"""
from alembic import op

revision = '20261228_resource_db_indexes'
down_revision = '20261223e_outputs_e_read_at'
branch_labels = None
depends_on = None

INDEXES = (
    ('ix_publication_deliveries_operation_status_id',
     'publication_deliveries', ('operation', 'status', 'id')),
    ('ix_publication_deliveries_status_updated',
     'publication_deliveries', ('status', 'updated_at')),
    ('ix_hist_forward_receipts_status_created',
     'historical_forward_receipts', ('validation_status', 'created_at')),
)


def upgrade():
    if op.get_bind().dialect.name == 'postgresql':
        with op.get_context().autocommit_block():
            for name, table, columns in INDEXES:
                op.execute(f'DROP INDEX IF EXISTS {name}')
                op.execute(
                    f'CREATE INDEX CONCURRENTLY {name} '
                    f'ON {table} ({", ".join(columns)})')
    else:
        for name, table, columns in INDEXES:
            op.create_index(name, table, list(columns))


def downgrade():
    if op.get_bind().dialect.name == 'postgresql':
        with op.get_context().autocommit_block():
            for name, _table, _columns in reversed(INDEXES):
                op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS {name}')
    else:
        for name, table, _columns in reversed(INDEXES):
            op.drop_index(name, table_name=table)
