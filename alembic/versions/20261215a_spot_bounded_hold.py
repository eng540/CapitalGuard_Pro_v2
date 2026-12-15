"""Arm a bounded expiry on a stranded Spot probe observation hold; delete nothing.

A claim stranded with claim_expires_at IS NULL (ambiguous outcome under the old
never-expiring hold) freezes the probe until manual intervention. Arm the same
one-hour window new holds get, so the stranded claim recovers in-band. Rows are
updated, never deleted.
"""
from alembic import op


revision = '20261215a_spot_bounded_hold'
down_revision = '20261214d_spot_claim_expiry'
branch_labels = None
depends_on = None


def upgrade():
    op.execute('''
        UPDATE native_spot_probe_gate
            SET claim_expires_at = clock_timestamp() + interval '1 hour'
        WHERE id = 1 AND claim IS NOT NULL AND claim_expires_at IS NULL
    ''')


def downgrade():
    # Re-arming the never-expiring hold would re-create the freeze; leave the row.
    pass
