"""PTB persistence table: PostgreSQL replaces the stopped external Redis.

2026-12-24 the external Redis stopped answering and Core refused to
start (/ready 502). PTB user/chat/bot/callback/conversation entries now
live in the existing PostgreSQL database when Redis does not answer;
no sixth service, no external dependency. Payload is the same JSON
codec text the Redis backend stored.

Rollback lifecycle (state is preserved, never dropped):
- upgrade (fresh): create ``telegram_persistence_entries`` only. No
  archive table exists at head, so schema parity on a fresh database
  and on a downgrade/re-upgrade cycle is identical.
- upgrade with an archive (left by a downgrade): restore its rows
  into the main table (a row already there is newer and wins), then
  DROP the archive -- consumed, never left behind. This includes the
  sticky backend-selection marker, so a re-upgraded Core keeps
  PostgreSQL as its state store instead of reselecting Redis on ping.
- downgrade: the previous release refuses this schema revision, so
  rolling back means downgrading with THIS binary first. That
  downgrade archives every entry (marker included) into
  ``telegram_persistence_entries_archive`` and only then drops the
  main table; with no entries no archive is created, so a full
  downgrade to base leaves no table behind. The previous release
  does not read the archive (it needs a working Redis); the archived
  state is preserved untouched until a re-upgrade restores it.
- repeated downgrade (main already absent): no-op; an existing
  archive is untouched.
"""
import sqlalchemy as sa
from alembic import op

revision = '20261224_telegram_persistence'
down_revision = '20261223c_outputs_c_box'
branch_labels = None
depends_on = None

def _columns():
    return (
        sa.Column('namespace', sa.String(32), nullable=False),
        sa.Column('entry_key', sa.String(255), nullable=False),
        sa.Column('payload', sa.Text(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.PrimaryKeyConstraint('namespace', 'entry_key'),
    )


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table('telegram_persistence_entries'):
        op.create_table('telegram_persistence_entries', *_columns())
    if inspector.has_table('telegram_persistence_entries_archive'):
        # Restore state archived by a downgrade, then DROP the archive:
        # consumed means gone, not left behind a schema parity check.
        # A row already in the main table is newer and wins.
        op.execute(sa.text(
            "INSERT INTO telegram_persistence_entries"
            " (namespace, entry_key, payload, updated_at)"
            " SELECT namespace, entry_key, payload, updated_at"
            " FROM telegram_persistence_entries_archive AS archived"
            " WHERE NOT EXISTS ("
            "  SELECT 1 FROM telegram_persistence_entries AS current"
            "  WHERE current.namespace = archived.namespace"
            "  AND current.entry_key = archived.entry_key)"))
        op.drop_table('telegram_persistence_entries_archive')


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table('telegram_persistence_entries'):
        return  # Nothing to lose; an existing archive stays untouched.
    rows = bind.execute(sa.text(
        "SELECT count(*) FROM telegram_persistence_entries")).scalar()
    if rows:
        if not inspector.has_table('telegram_persistence_entries_archive'):
            op.create_table('telegram_persistence_entries_archive', *_columns())
        # Archive before dropping: the rows being downgraded away are
        # the newest state and win over any older archived row with
        # the same key; archive-only rows are kept.
        op.execute(sa.text(
            "DELETE FROM telegram_persistence_entries_archive"
            " WHERE EXISTS ("
            "  SELECT 1 FROM telegram_persistence_entries AS current"
            "  WHERE current.namespace ="
            "   telegram_persistence_entries_archive.namespace"
            "  AND current.entry_key ="
            "   telegram_persistence_entries_archive.entry_key)"))
        op.execute(sa.text(
            "INSERT INTO telegram_persistence_entries_archive"
            " (namespace, entry_key, payload, updated_at)"
            " SELECT namespace, entry_key, payload, updated_at"
            " FROM telegram_persistence_entries"))
    op.drop_table('telegram_persistence_entries')
