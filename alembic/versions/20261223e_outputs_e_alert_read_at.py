"""Outputs E: recipient read stamp for the «تنبيهاتي» centre."""
import sqlalchemy as sa
from alembic import op

revision = '20261223e_outputs_e_read_at'
down_revision = '20261223d_outputs_d_upgrade'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('publication_deliveries',
                  sa.Column('read_at', sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column('publication_deliveries', 'read_at')
