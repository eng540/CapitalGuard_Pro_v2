"""Add a nullable ordered entry checkpoint; no default or backfill (V5-01/V5-02)."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '20261213b_add_stage_b_progress'
down_revision = '20261213_add_stage_b_acceptance'
branch_labels = None
depends_on = None


def _bound_wait():
    if op.get_context().dialect.name == 'postgresql':
        op.execute(sa.text("SET LOCAL lock_timeout = '2000ms'"))


def upgrade():
    _bound_wait()
    kind = sa.JSON().with_variant(JSONB(), 'postgresql')
    op.add_column('recommendations', sa.Column('native_entry_progress', kind, nullable=True))


def downgrade():
    if op.get_context().dialect.name != 'postgresql':
        raise RuntimeError('Stage B progress downgrade requires PostgreSQL')
    _bound_wait()
    op.execute(sa.text('LOCK TABLE recommendations IN ACCESS EXCLUSIVE MODE'))
    if op.get_bind().scalar(sa.text('SELECT EXISTS (SELECT 1 FROM recommendations WHERE native_entry_progress IS NOT NULL)')):
        raise RuntimeError('Refusing to drop populated Stage B entry progress')
    op.drop_column('recommendations', 'native_entry_progress')
