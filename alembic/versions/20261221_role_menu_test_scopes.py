"""Keep enough evidence to remove only our additional Telegram menu overrides."""
from alembic import op
import sqlalchemy as sa

revision = '20261221_role_menu_scopes'
down_revision = '20261220_hist_corrections'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'role_menu_test_scopes',
        sa.Column('bot_id', sa.BigInteger(), primary_key=True),
        sa.Column('chat_id', sa.BigInteger(), primary_key=True),
        sa.Column('language', sa.String(2), primary_key=True),
    )


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT 1 FROM role_menu_test_scopes LIMIT 1')):
        raise RuntimeError('Clear the additional role-menu cohort and verify Telegram scope cleanup before downgrade')
    op.drop_table('role_menu_test_scopes')
