"""Outputs D: durable analyst-upgrade requests with a recorded decision reason."""
import sqlalchemy as sa
from alembic import op

revision = '20261223d_outputs_d_upgrade'
down_revision = '20261224_telegram_persistence'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'analyst_upgrade_requests',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('telegram_user_id', sa.BigInteger(), nullable=False),
        sa.Column('status', sa.String(16), nullable=False, server_default='pending'),
        sa.Column('requester_name', sa.String(128), nullable=True),
        sa.Column('requester_username', sa.String(64), nullable=True),
        sa.Column('owner_notified_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('owner_notice_attempts', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('owner_notice_next_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('owner_notice_retry_after_until', sa.DateTime(timezone=True), nullable=True),
        sa.Column('owner_notice_claim_token', sa.String(36), nullable=True),
        sa.Column('owner_notice_claim_expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('decision_reason', sa.Text(), nullable=True),
        sa.Column('decided_by_telegram_id', sa.BigInteger(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('pending','approved','rejected')",
                           name='ck_analyst_upgrade_requests_status'),
    )
    op.create_index('ix_analyst_upgrade_requests_telegram_user_id',
                    'analyst_upgrade_requests', ['telegram_user_id'])
    op.create_index('uq_analyst_upgrade_requests_one_pending',
                    'analyst_upgrade_requests', ['telegram_user_id'], unique=True,
                    postgresql_where=sa.text("status = 'pending'"),
                    sqlite_where=sa.text("status = 'pending'"))


def downgrade():
    op.drop_index('uq_analyst_upgrade_requests_one_pending',
                  table_name='analyst_upgrade_requests')
    op.drop_index('ix_analyst_upgrade_requests_telegram_user_id',
                  table_name='analyst_upgrade_requests')
    op.drop_table('analyst_upgrade_requests')
