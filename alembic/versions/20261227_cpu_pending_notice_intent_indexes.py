"""CPU: partial indexes for the 15s private-notice-intent recovery scan.

recover_private_notice_intents (publication_outbox_service) runs on every
outbox sweep (15s) filtering only on
event_data['private_notice_intent']['state'] == 'pending'. Without an
index that is a sequential scan of recommendation_events (plus JSON
extraction per row) 5,760 times a day, even when no intent is pending.
These partial indexes hold only pending-intent rows (normally zero), so
the scan becomes an index lookup; query, timing and semantics unchanged.

PostgreSQL only: event_data is JSONB there; SQLite (tests/dev) keeps the
previous behaviour, so the migration is a no-op off PostgreSQL.
"""
from alembic import op

revision = '20261227_cpu_notice_intent_idx'
down_revision = '20261223e_outputs_e_read_at'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql':
        return
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_rec_events_pending_notice_intent "
        "ON recommendation_events (id DESC) "
        "WHERE ((event_data -> 'private_notice_intent' ->> 'state') = 'pending')"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_trade_events_pending_notice_intent "
        "ON user_trade_events (id DESC) "
        "WHERE (event_type = 'PRIVATE_NOTICE_INTENT' "
        "AND (event_data -> 'private_notice_intent' ->> 'state') = 'pending')"
    )


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql':
        return
    op.execute("DROP INDEX IF EXISTS ix_trade_events_pending_notice_intent")
    op.execute("DROP INDEX IF EXISTS ix_rec_events_pending_notice_intent")
