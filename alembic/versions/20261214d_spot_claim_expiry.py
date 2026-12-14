"""Add bounded expiry for new fenced Spot probe claims; retain unknown legacy holds."""
from alembic import op
import sqlalchemy as sa

revision = '20261214d_spot_claim_expiry'
down_revision = '20261214c_spot_probe_gate'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('native_spot_probe_gate', sa.Column('claim_expires_at', sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column('native_spot_probe_gate', 'claim_expires_at')
