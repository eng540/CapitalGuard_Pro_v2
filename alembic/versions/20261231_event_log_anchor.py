"""Tail anchor for the durable market event log.

The batch chain alone cannot detect deletion of the tail batch
(head + events): the remaining chain is simply shorter and valid.
The anchor row lives outside the log tables and is updated in the
same transaction as every batch write, naming the anchored tail
batch_seq, its head fingerprint, id_max and event total, chained to
the previous anchor state.  Declared limit: whole-database write
access can rewrite the anchor too; external publication of the
anchor fingerprint is the owner-decision step in the blueprint.

Revision ID: 20261231_event_log_anchor
Revises: 20261231_evaluation_checkpoints
"""
from alembic import op
import sqlalchemy as sa

revision = '20261231_event_log_anchor'
down_revision = '20261231_evaluation_checkpoints'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'market_event_log_anchor',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('venue', sa.String(32), nullable=False),
        sa.Column('market', sa.String(16), nullable=False),
        sa.Column('symbol', sa.String(32), nullable=False),
        sa.Column('anchored_batch_seq', sa.BigInteger(), nullable=False),
        sa.Column('anchored_head_fingerprint', sa.String(64),
                  nullable=False),
        sa.Column('anchored_id_max', sa.BigInteger(), nullable=False),
        sa.Column('anchored_event_total', sa.BigInteger(), nullable=False),
        sa.Column('anchor_fingerprint', sa.String(64), nullable=False),
        sa.Column('prev_anchor_fingerprint', sa.String(64),
                  nullable=False, server_default=''),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('venue', 'market', 'symbol',
                            name='uq_market_event_log_anchor_scope'),
    )
    op.create_index('ix_market_event_log_anchor_venue',
                    'market_event_log_anchor', ['venue'])
    op.create_index('ix_market_event_log_anchor_symbol',
                    'market_event_log_anchor', ['symbol'])


def downgrade() -> None:
    op.drop_table('market_event_log_anchor')
