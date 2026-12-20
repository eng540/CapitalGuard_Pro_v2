"""Give confirmed readings their own G4 records on the immutable source revision."""
from alembic import op
import sqlalchemy as sa

revision = '20261220_hist_corrections'
down_revision = '20261220_owner_controls'
branch_labels = None
depends_on = None

_TABLE = 'historical_recommendation_drafts'


def upgrade():
    with op.batch_alter_table(_TABLE) as batch:
        batch.add_column(sa.Column('correction_request_id', sa.String(40), nullable=False, server_default=''))
        batch.drop_constraint('uq_hist_draft_revision_kind', type_='unique')
        batch.create_unique_constraint('uq_hist_draft_revision_kind_request', ['revision_id', 'draft_kind', 'correction_request_id'])


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT 1 FROM historical_recommendation_drafts WHERE correction_request_id <> '' LIMIT 1")):
        raise RuntimeError('Cannot downgrade across stored historical confirmations')
    with op.batch_alter_table(_TABLE) as batch:
        batch.drop_constraint('uq_hist_draft_revision_kind_request', type_='unique')
        batch.create_unique_constraint('uq_hist_draft_revision_kind', ['revision_id', 'draft_kind'])
        batch.drop_column('correction_request_id')
