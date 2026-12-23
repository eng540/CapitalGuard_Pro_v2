"""Outputs D: durable analyst-upgrade requests with a recorded decision reason."""
import sqlalchemy as sa
from alembic import op

revision = '20261223d_outputs_d_upgrade'
down_revision = '20261223c_outputs_c_box'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'analyst_upgrade_requests',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('telegram_user_id', sa.BigInteger(), nullable=False),
        sa.Column('status', sa.String(16), nullable=False, server_default='pending'),
        sa.Column('decision_reason', sa.Text(), nullable=True),
        sa.Column('decided_by_telegram_id', sa.BigInteger(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('pending','approved','rejected')",
                           name='ck_analyst_upgrade_requests_status'),
    )
    op.create_index('ix_analyst_upgrade_requests_telegram_user_id',
                    'analyst_upgrade_requests', ['telegram_user_id'])


def downgrade():
    op.drop_index('ix_analyst_upgrade_requests_telegram_user_id',
                  table_name='analyst_upgrade_requests')
    op.drop_table('analyst_upgrade_requests')
