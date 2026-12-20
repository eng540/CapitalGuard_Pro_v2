"""Owner surface controls table; no rows = every toggleable surface open.

Archive lifecycle (complete, no orphan table in any state):
- upgrade (fresh): create ``owner_surface_controls`` only. No archive
  table exists at head, so schema parity on a fresh database and on a
  downgrade/re-upgrade cycle is identical.
- upgrade with a legacy archive (left by an older downgrade): restore
  its rows into the main table (a row already there is the newer owner
  decision and wins), then DROP the archive table -- consumed, never
  left behind empty.
- downgrade: REFUSED with a declared reason while any surface is
  non-open. A pre-controls binary cannot enforce owner restrictions,
  so rolling the schema back under a live restriction would silently
  reopen it; the owner first opens the surfaces (a recorded decision)
  or stays on the compatible version. The refusal leaves the schema
  and every restriction untouched.
- downgrade with only open/no rows: archive those open rows only if
  any exist (an explicit owner "open" decision is preserved for the
  next upgrade), then drop the main table. With no rows at all no
  archive is created, so a full downgrade to base leaves no table
  behind.
- repeated downgrade (main already absent): no-op; an existing archive
  is untouched. Repeated upgrade: no-op beyond the archive consume
  above.

While downgraded, the runtime gate enforces any archived row and
otherwise refuses with a declared Arabic 503 (schema incompatible with
the running version) instead of guessing "open".
"""
import sqlalchemy as sa
from alembic import op

revision = '20261220_owner_controls'
down_revision = '20261220_backup_schedule'
branch_labels = None
depends_on = None

_COLUMNS = (
    sa.Column('surface_key', sa.String(64), primary_key=True),
    sa.Column('state', sa.String(16), nullable=False),
    sa.Column('reason', sa.String(500), nullable=False, server_default=''),
    sa.Column('updated_by_telegram_id', sa.BigInteger(), nullable=True),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True),
)
_STATE_CHECK = sa.CheckConstraint(
    "state IN ('open', 'restricted', 'paused')",
    name='ck_owner_surface_controls_state')


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == 'postgresql':
        op.execute(sa.text("SET LOCAL lock_timeout = '2000ms'"))
    inspector = sa.inspect(bind)
    if not inspector.has_table('owner_surface_controls'):
        op.create_table('owner_surface_controls', *_COLUMNS, _STATE_CHECK)
    if inspector.has_table('owner_surface_controls_archive'):
        # Restore rows archived by a previous downgrade, then DROP the
        # archive: consumed means gone, not left empty behind a schema
        # parity check. This runs even when the main table already
        # existed (interrupted upgrade recreated it empty): an archived
        # row must never sit behind a silently-open empty table. A row
        # already in the main table is newer and wins the conflict.
        op.execute(sa.text(
            "INSERT INTO owner_surface_controls"
            " (surface_key, state, reason, updated_by_telegram_id, updated_at)"
            " SELECT surface_key, state, reason, updated_by_telegram_id, updated_at"
            " FROM owner_surface_controls_archive WHERE true"
            " ON CONFLICT (surface_key) DO NOTHING"))
        op.drop_table('owner_surface_controls_archive')


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == 'postgresql':
        op.execute(sa.text("SET LOCAL lock_timeout = '2000ms'"))
    inspector = sa.inspect(bind)
    if not inspector.has_table('owner_surface_controls'):
        return  # Nothing to lose; an existing archive stays untouched.
    live = bind.execute(sa.text(
        "SELECT surface_key, state FROM owner_surface_controls"
        " WHERE state <> 'open' ORDER BY surface_key")).fetchall()
    if live:
        # Fail closed, declared: a pre-controls binary would serve
        # these surfaces as if unrestricted. Nothing is changed.
        raise RuntimeError(
            "owner_surface_controls downgrade refused: live owner "
            "restrictions on " + ", ".join(f"{k}={s}" for k, s in live)
            + "; open every surface from the owner panel (a recorded "
            "decision) or stay on the compatible version. "
            "رفض خفض قاعدة البيانات: قيود مالك نافذة لا تستطيع النسخة "
            "السابقة تنفيذها؛ افتح الأسطح من لوحة المالك أولاً أو ابقَ "
            "على النسخة المتوافقة.")
    rows = bind.execute(sa.text(
        "SELECT count(*) FROM owner_surface_controls")).scalar()
    if rows:
        if not inspector.has_table('owner_surface_controls_archive'):
            op.create_table(
                'owner_surface_controls_archive', *_COLUMNS,
                sa.Column('archived_at', sa.DateTime(timezone=True),
                          nullable=False,
                          server_default=sa.text('CURRENT_TIMESTAMP')))
        op.execute(sa.text("DELETE FROM owner_surface_controls_archive"))
        op.execute(sa.text(
            "INSERT INTO owner_surface_controls_archive"
            " (surface_key, state, reason, updated_by_telegram_id, updated_at, archived_at)"
            " SELECT surface_key, state, reason, updated_by_telegram_id, updated_at,"
            " CURRENT_TIMESTAMP FROM owner_surface_controls"))
    op.drop_table('owner_surface_controls')
