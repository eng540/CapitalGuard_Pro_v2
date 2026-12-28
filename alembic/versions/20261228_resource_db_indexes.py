"""Resource batch 2026-12-28: indexes for the periodic scans.

The outbox maintenance sweep (every 15s) filters publication_deliveries
by operation+status ordered by id, and stale-PROCESSING recovery by
status+updated_at; the readiness receipt counters filter
historical_forward_receipts by validation_status+created_at. Without
these, each scan walks a ledger that only grows. Indexes only — no
data is deleted or rewritten.
"""
from alembic import op

revision = '20261228_resource_db_indexes'
down_revision = '20261223e_outputs_e_read_at'
branch_labels = None
depends_on = None


def upgrade():
    op.create_index(
        'ix_publication_deliveries_operation_status_id',
        'publication_deliveries',
        ['operation', 'status', 'id'],
    )
    op.create_index(
        'ix_publication_deliveries_status_updated',
        'publication_deliveries',
        ['status', 'updated_at'],
    )
    op.create_index(
        'ix_hist_forward_receipts_status_created',
        'historical_forward_receipts',
        ['validation_status', 'created_at'],
    )


def downgrade():
    op.drop_index('ix_hist_forward_receipts_status_created',
                  table_name='historical_forward_receipts')
    op.drop_index('ix_publication_deliveries_status_updated',
                  table_name='publication_deliveries')
    op.drop_index('ix_publication_deliveries_operation_status_id',
                  table_name='publication_deliveries')
