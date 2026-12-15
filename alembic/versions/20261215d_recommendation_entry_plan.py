"""Store explicitly accepted structured recommendation terms; no legacy backfill."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = '20261215d_rec_entry_plan'
down_revision = '20261215c_provider_throttle'
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name == 'postgresql':
        op.execute(sa.text("SET LOCAL lock_timeout = '2000ms'"))
    op.add_column('recommendations', sa.Column('entry_plan_terms', sa.JSON().with_variant(JSONB(), 'postgresql'), nullable=True))


def downgrade():
    if op.get_context().dialect.name != 'postgresql':
        raise RuntimeError('Recommendation entry plan downgrade requires PostgreSQL')
    op.execute(sa.text("SET LOCAL lock_timeout = '2000ms'"))
    op.execute(sa.text('LOCK TABLE recommendations IN ACCESS EXCLUSIVE MODE'))
    if op.get_bind().scalar(sa.text('SELECT EXISTS (SELECT 1 FROM recommendations WHERE entry_plan_terms IS NOT NULL)')):
        raise RuntimeError('Refusing to drop accepted recommendation plans')
    op.drop_column('recommendations', 'entry_plan_terms')
