"""Architecture audit 4.5: worker lease/fencing and shard assignment.

New tables only; no existing table or lifecycle rule is touched.
``path_leases`` is the liveness half of path ownership (owner,
checkpoint generation, assignment epoch, database-clock expiry,
evacuation state/drain bound); the fencing generation itself stays
on ``evaluation_checkpoints``.  ``shard_assignments`` is the audited
virtual-shard -> worker map with a monotonic epoch.  Downgrade drops
both tables (ownership bookkeeping only, no financial record).
"""
import sqlalchemy as sa
from alembic import op

revision = '20261231_path_leases'
down_revision = '20261231_event_log_anchor'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'path_leases',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('venue', sa.String(32), nullable=False),
        sa.Column('market', sa.String(16), nullable=False),
        sa.Column('symbol', sa.String(32), nullable=False),
        sa.Column('owner_id', sa.String(128), nullable=False),
        sa.Column('generation', sa.BigInteger(), nullable=False),
        sa.Column('assignment_epoch', sa.BigInteger(), nullable=False,
                  server_default='0'),
        sa.Column('state', sa.String(16), nullable=False,
                  server_default='active'),
        sa.Column('drain_until_agg_id', sa.BigInteger(), nullable=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('acquired_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('venue', 'market', 'symbol',
                            name='uq_path_lease_scope'),
    )
    op.create_table(
        'shard_assignments',
        sa.Column('shard_key', sa.String(96), primary_key=True),
        sa.Column('worker_id', sa.String(128), nullable=False),
        sa.Column('epoch', sa.BigInteger(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table('shard_assignments')
    op.drop_table('path_leases')
