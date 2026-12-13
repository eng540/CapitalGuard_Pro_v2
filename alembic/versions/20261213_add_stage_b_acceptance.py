"""Add dormant storage for explicit v5 Stage B acceptance (V5-01).

Nullable columns, no defaults and no backfill. No writer is authorized here.
The time bound is not, by itself, proof of a market sequence boundary.
"""
from alembic import op
import sqlalchemy as sa

revision = '20261213_add_stage_b_acceptance'
down_revision = '20261208d_add_user_trade_replay_marker'
branch_labels = None
depends_on = None

_TABLE = 'recommendations'
_FIELDS = (
    ('native_order_kind', sa.String(24)),
    ('native_price_policy', sa.String(24)),
    ('native_acceptance_revision', sa.String(64)),
    ('native_eligible_at', sa.DateTime(timezone=True)),
)


def _bound_lock_wait() -> None:
    # Transaction-local; emits SQL in offline plans as well. Abort on contention
    # rather than queue an exclusive table lock indefinitely during startup.
    if op.get_context().dialect.name == 'postgresql':
        op.execute(sa.text("SET LOCAL lock_timeout = '2000ms'"))


def upgrade() -> None:
    _bound_lock_wait()
    for name, kind in _FIELDS:
        op.add_column(_TABLE, sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    # Do not erase native acceptance data if this revision is later populated.
    # The PostgreSQL lock closes the check/drop race for local migration tests;
    # this is not a deployment rollback or writer compatibility mechanism.
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql':
        raise RuntimeError('Stage B acceptance downgrade requires PostgreSQL')
    _bound_lock_wait()
    bind.execute(sa.text('LOCK TABLE recommendations IN ACCESS EXCLUSIVE MODE'))
    populated = bind.execute(sa.text(
        'SELECT EXISTS (SELECT 1 FROM recommendations WHERE '
        'native_order_kind IS NOT NULL OR native_price_policy IS NOT NULL OR '
        'native_acceptance_revision IS NOT NULL OR native_eligible_at IS NOT NULL)'
    )).scalar_one()
    if populated:
        raise RuntimeError('Refusing to drop populated Stage B acceptance fields')
    for name, _ in reversed(_FIELDS):
        op.drop_column(_TABLE, name)
