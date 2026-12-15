"""Shared durable provider-throttle gate: one singleton row, additive only."""
from alembic import op
import sqlalchemy as sa


revision = '20261215c_provider_throttle'
down_revision = '20261215b_q9_attempt_ledger'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'provider_throttle',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('not_before', sa.DateTime(timezone=True), nullable=True),
        sa.Column('reason', sa.String(length=24), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade():
    op.drop_table('provider_throttle')
