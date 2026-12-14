"""Persist the native public Spot probe's service-wide throttle."""
from alembic import op
import sqlalchemy as sa

revision = '20261214c_spot_probe_gate'
down_revision = '20261213b_add_stage_b_progress'
branch_labels = None
depends_on = None


def upgrade():
    table = op.create_table(
        'native_spot_probe_gate',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('claim', sa.String(32), nullable=True),
        sa.Column('not_before', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint('id = 1', name='ck_native_spot_probe_singleton'),
        sa.CheckConstraint('claim IS NULL OR not_before IS NULL', name='ck_native_spot_probe_claim'),
    )
    op.bulk_insert(table, [{'id': 1, 'claim': None, 'not_before': None}])


def downgrade():
    op.drop_table('native_spot_probe_gate')
