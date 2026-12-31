"""Durable market event log (architecture phase 1 shadow writer).

Single head in this tree.  Parallel architecture phases must chain
their migrations after this revision at integration time, never as a
second head off 20261228_resource_db_indexes.

Revision ID: 20261231_market_event_log
Revises: 20261228_resource_db_indexes
"""
from alembic import op
import sqlalchemy as sa

revision = '20261231_market_event_log'
down_revision = '20261228_resource_db_indexes'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'market_event_log',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('venue', sa.String(32), nullable=False),
        sa.Column('market', sa.String(16), nullable=False),
        sa.Column('symbol', sa.String(32), nullable=False),
        sa.Column('agg_id', sa.BigInteger(), nullable=False),
        sa.Column('price', sa.String(64), nullable=False),
        sa.Column('qty', sa.String(64), nullable=True),
        sa.Column('event_time_ms', sa.BigInteger(), nullable=False),
        sa.Column('receive_time_ms', sa.BigInteger(), nullable=False),
        sa.Column('sources', sa.String(32), nullable=False),
        sa.Column('sequence_state', sa.String(16), nullable=False,
                  server_default='point'),
        sa.Column('window_n', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('low', sa.String(64), nullable=True),
        sa.Column('high', sa.String(64), nullable=True),
        sa.Column('event_time_end_ms', sa.BigInteger(), nullable=True),
        sa.Column('legs_json', sa.Text(), nullable=True),
        sa.Column('fingerprint', sa.String(64), nullable=False),
        sa.Column('batch_seq', sa.BigInteger(), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.UniqueConstraint('venue', 'market', 'symbol', 'agg_id',
                            name='uq_market_event_log_key'),
    )
    op.create_index('ix_market_event_log_venue', 'market_event_log', ['venue'])
    op.create_index('ix_market_event_log_symbol', 'market_event_log', ['symbol'])
    op.create_index('ix_market_event_log_batch_seq', 'market_event_log',
                    ['batch_seq'])
    op.create_table(
        'market_event_batch_head',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('venue', sa.String(32), nullable=False),
        sa.Column('market', sa.String(16), nullable=False),
        sa.Column('symbol', sa.String(32), nullable=False),
        sa.Column('batch_seq', sa.BigInteger(), nullable=False),
        sa.Column('id_min', sa.BigInteger(), nullable=False),
        sa.Column('id_max', sa.BigInteger(), nullable=False),
        sa.Column('event_count', sa.Integer(), nullable=False),
        sa.Column('fingerprint', sa.String(64), nullable=False),
        sa.Column('prev_fingerprint', sa.String(64), nullable=False,
                  server_default=''),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('venue', 'market', 'symbol', 'batch_seq',
                            name='uq_market_event_batch_seq'),
    )
    op.create_index('ix_market_event_batch_head_venue',
                    'market_event_batch_head', ['venue'])
    op.create_index('ix_market_event_batch_head_symbol',
                    'market_event_batch_head', ['symbol'])


def downgrade() -> None:
    op.drop_table('market_event_batch_head')
    op.drop_table('market_event_log')
