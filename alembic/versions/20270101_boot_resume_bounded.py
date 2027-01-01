"""Bounded boot resume: trusted verification horizon + batch index.

Adds the persisted point's verified horizon columns (NULL on
existing rows, so the first boot after upgrade verifies in full
once and records it) and the composite index boot verification
and recovery use to read one batch in position order.  On
PostgreSQL the index builds CONCURRENTLY (same pattern as
20261228_resource_db_indexes) so the entrypoint migration never
blocks writes on the growing event log; a failed concurrent build
is re-runnable because any leftover index of the name drops first.

Revision ID: 20270101_boot_resume_bounded
Revises: 20261231_progress_checkpoints
"""
from alembic import op
import sqlalchemy as sa

revision = '20270101_boot_resume_bounded'
down_revision = '20261231_progress_checkpoints'
branch_labels = None
depends_on = None

INDEXES = (
    ('ix_market_event_log_scope_batch_position', 'market_event_log',
     ('venue', 'market', 'symbol', 'batch_seq', 'position')),
    ('ix_evaluation_deposit_scope_start',
     'evaluation_interval_deposits',
     ('venue', 'market', 'symbol', 'interval_start_agg_id')),
    ('ix_evidence_manifest_scope_id', 'evidence_manifests',
     ('venue', 'market', 'symbol', 'id')),
    ('ix_evidence_manifest_scope_status_start', 'evidence_manifests',
     ('venue', 'market', 'symbol', 'status',
      'interval_start_agg_id')),
)


def upgrade() -> None:
    op.add_column('path_progress_checkpoints',
                  sa.Column('verified_batch_seq', sa.BigInteger(),
                            nullable=True))
    op.add_column('path_progress_checkpoints',
                  sa.Column('verified_event_total', sa.BigInteger(),
                            nullable=True))
    op.add_column('path_progress_checkpoints',
                  sa.Column('verified_head_fingerprint',
                            sa.String(64), nullable=True))
    op.add_column('path_progress_checkpoints',
                  sa.Column('verified_fingerprint', sa.String(64),
                            nullable=True))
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


def downgrade() -> None:
    if op.get_bind().dialect.name == 'postgresql':
        with op.get_context().autocommit_block():
            for name, _table, _columns in reversed(INDEXES):
                op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS {name}')
    else:
        for name, table, _columns in reversed(INDEXES):
            op.drop_index(name, table_name=table)
    op.drop_column('path_progress_checkpoints', 'verified_fingerprint')
    op.drop_column('path_progress_checkpoints',
                   'verified_head_fingerprint')
    op.drop_column('path_progress_checkpoints',
                   'verified_event_total')
    op.drop_column('path_progress_checkpoints', 'verified_batch_seq')
