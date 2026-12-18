"""Store one scalar trailing checkpoint alongside the existing stop. No backfill."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = '20261218_trailing_restart_cp'
down_revision = '20261215d_rec_entry_plan'
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name == 'postgresql':
        op.execute(sa.text("SET LOCAL lock_timeout = '2000ms'"))
    op.add_column('recommendations', sa.Column('trailing_restart_checkpoint',
        sa.JSON().with_variant(JSONB(), 'postgresql'), nullable=True))


def downgrade():
    if op.get_context().dialect.name == 'postgresql':
        op.execute(sa.text("SET LOCAL lock_timeout = '2000ms'"))
        op.execute(sa.text('LOCK TABLE recommendations IN ACCESS EXCLUSIVE MODE'))
    rec = sa.table('recommendations', sa.column('trailing_restart_checkpoint'))
    populated = sa.exists(sa.select(1).select_from(rec).where(rec.c.trailing_restart_checkpoint.is_not(None)))
    if op.get_bind().scalar(sa.select(populated)):
        raise RuntimeError('Refusing to remove stored trailing restart checkpoints; roll back the app with this column retained')
    op.drop_column('recommendations', 'trailing_restart_checkpoint')
