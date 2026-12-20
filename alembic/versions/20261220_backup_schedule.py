"""Persist scheduled backup cadence across restarts; no backup contents in this table."""
from alembic import op
import sqlalchemy as sa

revision = '20261220_backup_schedule'
down_revision = '20261218_trailing_restart_cp'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('backup_schedule',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('due_epoch', sa.BigInteger(), nullable=False),
        sa.Column('last_notice_kind', sa.String(24), nullable=True),
        sa.Column('lease_token', sa.String(32), nullable=True),
        sa.Column('lease_until', sa.BigInteger(), nullable=True),
        sa.Column('delivered_epoch', sa.BigInteger(), nullable=True),
    )
    # Zero is an uninitialized timestamp; first worker atomically seeds it.
    op.execute(sa.text('INSERT INTO backup_schedule (id, due_epoch) VALUES (1, 0)'))


def downgrade():
    op.drop_table('backup_schedule')
