"""Analyst-set pending validity on recommendations."""
from alembic import op
import sqlalchemy as sa

revision = '20261223b_valid_until'
down_revision = '20261223_audit_retry_jobs'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('recommendations',
                  sa.Column('valid_until', sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column('recommendations', 'valid_until')
