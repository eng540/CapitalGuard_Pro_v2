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
    for table in ('recommendations', 'user_trades'):
        op.add_column(table, sa.Column('entry_plan_terms', sa.JSON().with_variant(JSONB(), 'postgresql'), nullable=True))


def downgrade():
    if op.get_context().dialect.name != 'postgresql':
        raise RuntimeError('Recommendation entry plan downgrade requires PostgreSQL')
    op.execute(sa.text("SET LOCAL lock_timeout = '2000ms'"))
    op.execute(sa.text('LOCK TABLE recommendations, user_trades IN ACCESS EXCLUSIVE MODE'))
    for table in ('recommendations', 'user_trades'):
        if op.get_bind().scalar(sa.select(sa.exists(sa.select(sa.literal(1)).select_from(sa.table(table)).where(
                sa.column('entry_plan_terms').is_not(None))))):
            raise RuntimeError('Refusing to drop accepted recommendation plans')
    for table in ('user_trades', 'recommendations'):
        op.drop_column(table, 'entry_plan_terms')
