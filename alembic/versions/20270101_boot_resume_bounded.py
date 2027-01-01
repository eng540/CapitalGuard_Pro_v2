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

INDEX = 'ix_market_event_log_scope_batch_position'
COLUMNS = ('venue', 'market', 'symbol', 'batch_seq', 'position')


def upgrade() -> None:
    op.add_column('path_progress_checkpoints',
                  sa.Column('verified_batch_seq', sa.BigInteger(),
                            nullable=True))
    op.add_column('path_progress_checkpoints',
                  sa.Column('verified_head_fingerprint',
                            sa.String(64), nullable=True))
    op.add_column('path_progress_checkpoints',
                  sa.Column('verified_fingerprint', sa.String(64),
                            nullable=True))
    if op.get_bind().dialect.name == 'postgresql':
        with op.get_context().autocommit_block():
            op.execute(f'DROP INDEX IF EXISTS {INDEX}')
            op.execute(
                f'CREATE INDEX CONCURRENTLY {INDEX} '
                f'ON market_event_log ({", ".join(COLUMNS)})')
    else:
        op.create_index(INDEX, 'market_event_log', list(COLUMNS))


def downgrade() -> None:
    if op.get_bind().dialect.name == 'postgresql':
        with op.get_context().autocommit_block():
            op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS {INDEX}')
    else:
        op.drop_index(INDEX, table_name='market_event_log')
    op.drop_column('path_progress_checkpoints', 'verified_fingerprint')
    op.drop_column('path_progress_checkpoints',
                   'verified_head_fingerprint')
    op.drop_column('path_progress_checkpoints', 'verified_batch_seq')
