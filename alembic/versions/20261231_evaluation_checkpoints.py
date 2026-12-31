"""Architecture phase 2: durable evaluation checkpoints.

One row per (venue, market, symbol) path: last evaluated agg_id, the
event-log batch that carried it, the evaluated interval fingerprint, and
the monotonic ownership generation.  New table only; no existing table
or lifecycle rule is touched.  Downgrade drops the table (progress
bookkeeping only, no financial record lives here).
"""
import sqlalchemy as sa
from alembic import op

revision = '20261231_evaluation_checkpoints'
down_revision = '20261231_market_event_log'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'evaluation_checkpoints',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('venue', sa.String(32), nullable=False),
        sa.Column('market', sa.String(16), nullable=False),
        sa.Column('symbol', sa.String(32), nullable=False),
        sa.Column('interval_start_agg_id', sa.BigInteger(), nullable=True),
        sa.Column('last_evaluated_agg_id', sa.BigInteger(), nullable=True),
        sa.Column('batch_seq', sa.BigInteger(), nullable=True),
        sa.Column('interval_fingerprint', sa.String(64), nullable=True),
        sa.Column('generation', sa.BigInteger(), nullable=False, server_default='1'),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('venue', 'market', 'symbol',
                            name='uq_evaluation_checkpoint_path'),
    )


    op.create_table(
        'evaluation_interval_deposits',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('venue', sa.String(32), nullable=False),
        sa.Column('market', sa.String(16), nullable=False),
        sa.Column('symbol', sa.String(32), nullable=False),
        sa.Column('interval_start_agg_id', sa.BigInteger(), nullable=False),
        sa.Column('interval_end_agg_id', sa.BigInteger(), nullable=False),
        sa.Column('batch_seq', sa.BigInteger(), nullable=False),
        sa.Column('interval_fingerprint', sa.String(64), nullable=False),
        sa.Column('generation', sa.BigInteger(), nullable=False),
        sa.Column('result_count', sa.BigInteger(), nullable=False, server_default='0'),
        sa.Column('result_fingerprint', sa.String(64), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('venue', 'market', 'symbol',
                            'interval_end_agg_id',
                            name='uq_evaluation_deposit_path_end'),
    )

    op.create_table(
        'evaluation_results',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('venue', sa.String(32), nullable=False),
        sa.Column('market', sa.String(16), nullable=False),
        sa.Column('symbol', sa.String(32), nullable=False),
        sa.Column('agg_start', sa.BigInteger(), nullable=False),
        sa.Column('agg_end', sa.BigInteger(), nullable=False),
        sa.Column('transition_key', sa.String(96), nullable=False),
        sa.Column('subject_type', sa.String(32), nullable=False),
        sa.Column('subject_id', sa.BigInteger(), nullable=True),
        sa.Column('event_id', sa.BigInteger(), nullable=True),
        sa.Column('action', sa.String(64), nullable=False),
        sa.Column('result_status', sa.String(64), nullable=True),
        sa.Column('payload_json', sa.Text(), nullable=False,
                  server_default='{}'),
        sa.Column('fingerprint', sa.String(64), nullable=False),
        sa.Column('generation', sa.BigInteger(), nullable=False),
        sa.Column('checkpoint_batch_seq', sa.BigInteger(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('venue', 'market', 'symbol', 'transition_key',
                            name='uq_evaluation_result_path_transition'),
    )

def downgrade():
    op.drop_table('evaluation_results')
    op.drop_table('evaluation_interval_deposits')
    op.drop_table('evaluation_checkpoints')
