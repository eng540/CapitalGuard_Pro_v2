"""Outputs C: private notices for personal trades in the same durable box.

publication_deliveries.recommendation_id becomes nullable and gains
user_trade_id, so a trader's own-trade financial notice (no source
recommendation) is durable with an idempotency key and a readable web
receipt instead of a direct, losable private send.
"""
import sqlalchemy as sa
from alembic import op

revision = '20261223c_outputs_c_box'
down_revision = '20261223b_valid_until'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('publication_deliveries') as batch:
        batch.alter_column('recommendation_id', existing_type=sa.Integer(), nullable=True)
        batch.add_column(sa.Column('user_trade_id', sa.Integer(), nullable=True))
        batch.create_foreign_key(
            'fk_publication_deliveries_user_trade_id', 'user_trades',
            ['user_trade_id'], ['id'], ondelete='CASCADE')
    op.create_index('ix_publication_deliveries_user_trade_id',
                    'publication_deliveries', ['user_trade_id'])


def downgrade():
    op.drop_index('ix_publication_deliveries_user_trade_id',
                  table_name='publication_deliveries')
    with op.batch_alter_table('publication_deliveries') as batch:
        batch.drop_constraint('fk_publication_deliveries_user_trade_id', type_='foreignkey')
        batch.drop_column('user_trade_id')
        batch.alter_column('recommendation_id', existing_type=sa.Integer(), nullable=False)
