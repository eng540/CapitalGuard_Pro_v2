"""Durable market gaps + evidence manifest (selective recovery).

Chained after the event-log anchor head in this tree.  Parallel
architecture owners (checkpoints/resumer, worker lease) must chain
their migrations after this revision at integration time, never as a
second head off 20261231_event_log_anchor.

Revision ID: 20261231_market_gaps
Revises: 20261231_event_log_anchor
"""
from alembic import op
import sqlalchemy as sa

revision = '20261231_market_gaps'
down_revision = '20261231_event_log_anchor'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'market_gaps',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('venue', sa.String(32), nullable=False),
        sa.Column('market', sa.String(16), nullable=False),
        sa.Column('symbol', sa.String(32), nullable=False),
        sa.Column('cause', sa.String(32), nullable=False),
        sa.Column('state', sa.String(32), nullable=False,
                  server_default='SUSPECTED'),
        sa.Column('start_agg_id', sa.BigInteger(), nullable=True),
        sa.Column('end_agg_id_exclusive', sa.BigInteger(), nullable=True),
        sa.Column('start_time_ms', sa.BigInteger(), nullable=True),
        sa.Column('end_time_ms_exclusive', sa.BigInteger(), nullable=True),
        sa.Column('retention_deadline_ms', sa.BigInteger(), nullable=True),
        sa.Column('financial_decisiveness', sa.Integer(), nullable=False,
                  server_default='0'),
        sa.Column('origin_ids_json', sa.Text(), nullable=False,
                  server_default='[]'),
        sa.Column('unprovable_reason', sa.String(64), nullable=True),
        sa.Column('held_reason', sa.Text(), nullable=True),
        sa.Column('disposition', sa.Text(), nullable=True),
        sa.Column('proof_plan_fingerprint', sa.String(64), nullable=True),
        sa.Column('history_json', sa.Text(), nullable=False,
                  server_default='[]'),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index('ix_market_gaps_venue', 'market_gaps', ['venue'])
    op.create_index('ix_market_gaps_symbol', 'market_gaps', ['symbol'])
    op.create_index('ix_market_gaps_state', 'market_gaps', ['state'])
    op.create_index('ix_market_gaps_scope_state', 'market_gaps',
                    ['venue', 'market', 'symbol', 'state'])
    op.create_index('ix_market_gaps_retention', 'market_gaps',
                    ['retention_deadline_ms'])
    op.create_table(
        'market_gap_evidence',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('gap_id', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('start_ms', sa.BigInteger(), nullable=False),
        sa.Column('end_ms_exclusive', sa.BigInteger(), nullable=False),
        sa.Column('fingerprint', sa.String(64), nullable=False),
        sa.Column('item_count', sa.Integer(), nullable=False,
                  server_default='0'),
        sa.Column('verified', sa.Boolean(), nullable=False,
                  server_default='0'),
        sa.Column('verify_reasons_json', sa.Text(), nullable=False,
                  server_default='[]'),
        sa.Column('captured_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('gap_id', 'kind', 'start_ms', 'end_ms_exclusive',
                            'fingerprint',
                            name='uq_market_gap_evidence_obj'),
    )
    op.create_index('ix_market_gap_evidence_gap_id', 'market_gap_evidence',
                    ['gap_id'])
    op.create_index('ix_market_gap_evidence_gap', 'market_gap_evidence',
                    ['gap_id', 'kind'])


def downgrade() -> None:
    op.drop_table('market_gap_evidence')
    op.drop_table('market_gaps')
