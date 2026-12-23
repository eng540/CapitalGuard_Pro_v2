"""Durable PARTIAL channel-audit resume work record (one job per audit)."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '20261223_audit_retry_jobs'
down_revision = '20261221_role_menu_scopes'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'channel_audit_retry_jobs',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('batch_id', sa.Integer(),
                  sa.ForeignKey('historical_import_batches.id'),
                  nullable=False, unique=True),
        sa.Column('actor_id', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(16), nullable=False,
                  server_default='SCHEDULED'),
        sa.Column('receipt_ids',
                  sa.JSON().with_variant(postgresql.JSONB(), 'postgresql'),
                  nullable=True),
        sa.Column('rounds', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('next_attempt_at', sa.DateTime(timezone=True),
                  nullable=False, server_default=sa.func.now()),
        sa.Column('lease_until', sa.DateTime(timezone=True), nullable=True),
        sa.Column('claim_token', sa.String(64), nullable=True),
        sa.Column('last_reason', sa.String(64), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.CheckConstraint(
            "status IN ('SCHEDULED', 'CLAIMED', 'DONE', 'EXHAUSTED')",
            name='ck_channel_audit_retry_jobs_status'),
    )
    op.create_index('ix_channel_audit_retry_jobs_status_next',
                    'channel_audit_retry_jobs', ['status', 'next_attempt_at'])


def downgrade():
    if op.get_bind().scalar(sa.text(
            "SELECT 1 FROM channel_audit_retry_jobs "
            "WHERE status IN ('SCHEDULED', 'CLAIMED') LIMIT 1")):
        raise RuntimeError(
            'Scheduled channel-audit resumes exist; let them finish or '
            'exhaust before downgrade so no PARTIAL loses its work record')
    op.drop_index('ix_channel_audit_retry_jobs_status_next',
                  table_name='channel_audit_retry_jobs')
    op.drop_table('channel_audit_retry_jobs')
