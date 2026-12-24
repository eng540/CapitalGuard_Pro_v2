"""PTB persistence table: PostgreSQL replaces the stopped external Redis.

2026-12-24 the external Redis stopped answering and Core refused to
start (/ready 502). PTB user/chat/bot/callback/conversation entries now
live in the existing PostgreSQL database when Redis does not answer;
no sixth service, no external dependency. Payload is the same JSON
codec text the Redis backend stored.
"""
import sqlalchemy as sa
from alembic import op

revision = '20261224_telegram_persistence'
down_revision = '20261223c_outputs_c_box'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'telegram_persistence_entries',
        sa.Column('namespace', sa.String(32), nullable=False),
        sa.Column('entry_key', sa.String(255), nullable=False),
        sa.Column('payload', sa.Text(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.PrimaryKeyConstraint('namespace', 'entry_key'),
    )


def downgrade():
    op.drop_table('telegram_persistence_entries')
