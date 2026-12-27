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

Migration safety: the entrypoint runs `alembic upgrade head` synchronously
at startup, and a plain CREATE INDEX inside the migration transaction
would block writes on both event tables for the whole build. The indexes
are therefore built CONCURRENTLY inside an autocommit block, outside the
migration transaction, so inserts keep flowing (same pattern as
20261208c_add_user_trade_event_key). A failed concurrent build leaves an
INVALID index behind, and CREATE INDEX CONCURRENTLY IF NOT EXISTS would
then silently skip it forever, so each index is first checked in
pg_index: a valid existing index is kept, an invalid leftover is dropped
concurrently and rebuilt, an absent one is built. That makes upgrade
re-runnable after a partial failure (the version stamp is only written
once both indexes exist). Downgrade drops concurrently the same way.
"""
from alembic import op
import sqlalchemy as sa

revision = '20261227_cpu_notice_intent_idx'
down_revision = '20261223e_outputs_e_read_at'
branch_labels = None
depends_on = None

_INDEXES = (
    (
        'ix_rec_events_pending_notice_intent',
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS "
        "ix_rec_events_pending_notice_intent "
        "ON recommendation_events (id DESC) "
        "WHERE ((event_data -> 'private_notice_intent' ->> 'state') = 'pending')",
    ),
    (
        'ix_trade_events_pending_notice_intent',
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS "
        "ix_trade_events_pending_notice_intent "
        "ON user_trade_events (id DESC) "
        "WHERE (event_type = 'PRIVATE_NOTICE_INTENT' "
        "AND (event_data -> 'private_notice_intent' ->> 'state') = 'pending')",
    ),
)


def _index_is_valid(bind, name):
    """True/False for an existing index in the current schema, None if absent."""
    row = bind.execute(
        sa.text(
            "SELECT i.indisvalid FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid "
            "JOIN pg_class t ON t.oid = i.indrelid "
            "JOIN pg_namespace n ON n.oid = t.relnamespace "
            "WHERE c.relname = :name AND n.nspname = current_schema()"
        ),
        {'name': name},
    ).first()
    return None if row is None else bool(row[0])


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql':
        return
    with op.get_context().autocommit_block():
        for name, ddl in _INDEXES:
            valid = _index_is_valid(bind, name)
            if valid:
                continue
            if valid is False:
                # Leftover of a failed concurrent build: IF NOT EXISTS
                # would skip it and leave the scan unindexed forever.
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
            op.execute(ddl)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql':
        return
    with op.get_context().autocommit_block():
        for name, _ddl in reversed(_INDEXES):
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
