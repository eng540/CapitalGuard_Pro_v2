"""Durable q9 completion-attempt ledger (bounds retries per item, counts only).

Additive table only. No backfill: signals with no rows simply have no recorded
attempts yet, and the 24h budget starts counting from the first sweep after
deploy. Nothing is deleted or reinterpreted.
"""
from alembic import op
import sqlalchemy as sa


revision = '20261215b_q9_attempt_ledger'
down_revision = '20261215a_spot_bounded_hold'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'historical_completion_attempts',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('signal_id', sa.Integer(), sa.ForeignKey('historical_signals.id', ondelete='CASCADE'), nullable=False),
        sa.Column('attempted_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('outcome', sa.String(length=16), nullable=False),
    )
    op.create_index('ix_historical_completion_attempts_signal_id', 'historical_completion_attempts', ['signal_id'])
    op.create_index('ix_historical_completion_attempts_attempted_at', 'historical_completion_attempts', ['attempted_at'])


def downgrade():
    op.drop_index('ix_historical_completion_attempts_attempted_at', table_name='historical_completion_attempts')
    op.drop_index('ix_historical_completion_attempts_signal_id', table_name='historical_completion_attempts')
    op.drop_table('historical_completion_attempts')
