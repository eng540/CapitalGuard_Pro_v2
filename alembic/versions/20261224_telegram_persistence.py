"""PTB persistence table: PostgreSQL replaces the stopped external Redis.

2026-12-24 the external Redis stopped answering and Core refused to
start (/ready 502). PTB user/chat/bot/callback/conversation entries now
live in the existing PostgreSQL database when Redis does not answer;
no sixth service, no external dependency. Payload is the same JSON
codec text the Redis backend stored.

Rollback lifecycle (the previous release reads ONLY Redis, in the
``ptb:v2:*`` layout, and refuses to start without a working Redis --
so a preserving rollback must put the state back there, not in a
PostgreSQL archive the old release cannot read):
- upgrade (fresh): create ``telegram_persistence_entries`` only, so
  schema parity on a fresh database and on a downgrade/re-upgrade
  cycle is identical.
- upgrade with a legacy archive (left by the earlier archive-only
  downgrade): restore its rows into the main table (a row already
  there is newer and wins), then DROP the archive -- consumed, never
  left behind. This includes the sticky backend-selection marker.
- downgrade with entries (main and/or legacy archive): FIRST fence
  the Core writer -- LOCK TABLE ... IN ACCESS EXCLUSIVE MODE on both
  tables inside the migration transaction, before the snapshot
  SELECT and held until the DROP commits -- so no Core commit can
  land between snapshot and drop and vanish; a writer blocked by
  the fence fails loudly on the dropped table instead of committing
  into the gap. If the marker says the pre-transition Redis baseline
  was never imported into PostgreSQL (``redis_baseline`` pending, a
  legacy marker, or marker-only state), the snapshot is first MERGED
  with the state still in Redis -- PostgreSQL entries win per entry,
  outage deletions (tombstone rows) stay deleted -- so the export
  can never wipe the original user/chat/bot/callback keys with an
  empty or partial snapshot. Once the baseline was imported,
  PostgreSQL is the whole state and no merge happens, so entries
  deleted there cannot resurrect from stale Redis. Then export every
  entry to Redis in the exact
  layout the previous release reads
  (``ptb:v2:bot_data``/``callback_data`` plain keys,
  ``ptb:v2:chat_data``/``user_data``/``conversations`` hashes, same
  codec payload bytes) as ONE atomic MULTI/EXEC transaction
  (stale-key deletes included, so entries deleted in PostgreSQL
  cannot resurrect): a previous-release process starting at any
  moment reads either the whole pre-export state or the whole
  exported snapshot, never a partial export. Verify by reading
  every key back. Only after that verified export are the
  PostgreSQL tables dropped; the sticky marker is not exported, so
  a later re-upgrade reselects Redis and keeps reading the state
  the old release maintained meanwhile -- one copy, no divergence.
  If REDIS_URL is unset or Redis does not answer, the downgrade
  REFUSES (raises before dropping anything): the state stays in
  PostgreSQL instead of being lost, and the previous release could
  not start without that Redis anyway. A partial Redis write on a
  failed export is harmless for the same reason: PostgreSQL remains
  authoritative and a retried downgrade re-exports wholesale.
- downgrade with no entries: nothing to preserve; drop the empty
  table(s), leave no archive behind, and do not touch Redis (with
  no transition recorded, Redis was the store all along).
"""
import json
import os

import sqlalchemy as sa
from alembic import op

revision = '20261224_telegram_persistence'
down_revision = '20261223c_outputs_c_box'
branch_labels = None
depends_on = None

# The exact layout the previous release's RedisPersistence reads.
_PLAIN_KEYS = {
    'bot_data': 'ptb:v2:bot_data',
    'callback_data': 'ptb:v2:callback_data',
}
_HASH_KEYS = {
    'chat_data': 'ptb:v2:chat_data',
    'user_data': 'ptb:v2:user_data',
    'conversations': 'ptb:v2:conversations',
}
_MARKER_NAMESPACE = '__backend__'
_TOMBSTONE_NAMESPACE = '__tombstone__'


def _baseline_pending(entries):
    """True unless the marker records the Redis baseline as imported.

    The marker payload is the app codec's dict encoding
    ({"__type__": "dict", "items": [[key, value], ...]}); parsed
    here without importing app code into the migration. A missing,
    legacy (no redis_baseline), or unreadable marker all mean the
    pre-transition Redis state may exist only in Redis, so the
    downgrade must merge it instead of exporting over it."""
    payload = entries.get((_MARKER_NAMESPACE, 'selection'))
    if payload is None:
        return True
    try:
        items = dict(json.loads(payload).get('items') or [])
    except Exception:
        return True
    return items.get('redis_baseline') != 'imported'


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
        # Restore state archived by the earlier archive-only downgrade,
        # then DROP the archive: consumed means gone, not left behind
        # a schema parity check. A row already in the main table is
        # newer and wins.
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


def _writer_fence_statements(dialect_name, tables):
    """SQL that fences the Core writer for the whole conversion.

    PostgreSQL: ACCESS EXCLUSIVE lock per table, taken before the
    snapshot and held by the migration transaction until the DROP
    commits -- a concurrent Core write either committed before the
    lock (and is in the snapshot) or blocks and then fails on the
    dropped table; it can never commit between SELECT and DROP.
    Other dialects (the SQLite test database) have no concurrent
    Core writer to fence and no such lock syntax."""
    if dialect_name != 'postgresql':
        return []
    # Main table first: it is the one the Core writer touches.
    ordered = sorted(tables, key=lambda t: t.endswith('_archive'))
    return [f'LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE'
            for table in ordered]


def _export_to_redis(entries, merge_baseline=False, tombstones=frozenset()):
    """Write entries where the previous release reads them, verified.

    entries: {(namespace, entry_key): payload_text}, marker and
    tombstones excluded by the caller. With merge_baseline, state
    still only in Redis (never imported into PostgreSQL) is merged
    under the PostgreSQL entries -- PostgreSQL wins per entry,
    tombstoned deletions stay deleted -- so a marker-only or partial
    snapshot never wipes the original keys. Raises (refusing the
    downgrade) when Redis is unavailable, an entry's namespace has
    no old-release layout, or the read-back does not match exactly.
    """
    plain = {}
    hashes = {key: {} for key in _HASH_KEYS.values()}
    for (namespace, entry_key), payload in entries.items():
        data = payload.encode('utf-8')
        if namespace in _PLAIN_KEYS:
            plain[_PLAIN_KEYS[namespace]] = data
        elif namespace in _HASH_KEYS:
            hashes[_HASH_KEYS[namespace]][entry_key.encode('utf-8')] = data
        else:
            raise RuntimeError(
                'Telegram persistence downgrade refused: entry namespace '
                f'{namespace!r} has no layout the previous release reads; '
                'state left in PostgreSQL, nothing dropped.')
    url = os.environ.get('REDIS_URL')
    if not url:
        raise RuntimeError(
            'Telegram persistence downgrade refused: REDIS_URL is not set, '
            'so state cannot be exported where the previous release '
            'reads it; state left in PostgreSQL, nothing dropped.')
    import redis
    try:
        client = redis.from_url(url, decode_responses=False,
                                socket_connect_timeout=2.0,
                                socket_timeout=2.0)
        client.ping()
        if merge_baseline:
            for namespace, key in _PLAIN_KEYS.items():
                existing = client.get(key)
                if (existing is not None and key not in plain
                        and f'{namespace}:' not in tombstones):
                    plain[key] = existing
            for namespace, key in _HASH_KEYS.items():
                for field, data in client.hgetall(key).items():
                    name = (field.decode('utf-8')
                            if isinstance(field, bytes) else str(field))
                    field = name.encode('utf-8')
                    if (field not in hashes[key]
                            and f'{namespace}:{name}' not in tombstones):
                        hashes[key][field] = data
        # ONE atomic MULTI/EXEC: stale-key deletes (an entry deleted
        # in PostgreSQL must not resurrect from the pre-transition
        # Redis copy) and every exported key land together, so a
        # previous-release process starting mid-conversion can never
        # read a partial export -- only the whole old state or the
        # whole exported snapshot.
        pipe = client.pipeline(transaction=True)
        for key in list(_PLAIN_KEYS.values()) + list(_HASH_KEYS.values()):
            pipe.delete(key)
        for key, data in plain.items():
            pipe.set(key, data)
        for key, fields in hashes.items():
            for field, data in fields.items():
                pipe.hset(key, field, data)
        pipe.execute()
        for key in _PLAIN_KEYS.values():
            if client.get(key) != plain.get(key):
                raise RuntimeError(
                    'Telegram persistence downgrade refused: Redis '
                    f'read-back mismatch on {key}; state left in '
                    'PostgreSQL, nothing dropped.')
        for key, fields in hashes.items():
            if client.hgetall(key) != fields:
                raise RuntimeError(
                    'Telegram persistence downgrade refused: Redis '
                    f'read-back mismatch on {key}; state left in '
                    'PostgreSQL, nothing dropped.')
    except RuntimeError:
        raise
    except Exception as exc:
        # Type only: the URL can embed credentials.
        raise RuntimeError(
            'Telegram persistence downgrade refused: Redis did not '
            f'answer ({type(exc).__name__}), so state cannot be '
            'exported where the previous release reads it; state left '
            'in PostgreSQL, nothing dropped.') from exc


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = [table for table in ('telegram_persistence_entries_archive',
                                  'telegram_persistence_entries')
              if inspector.has_table(table)]
    if not tables:
        return  # Nothing to lose.
    # Fence the Core writer BEFORE the snapshot, held by this
    # transaction until the DROP below commits: no commit can land
    # between SELECT and DROP and be lost.
    for statement in _writer_fence_statements(bind.dialect.name, tables):
        bind.execute(sa.text(statement))
    # Legacy archive first, main table over it: main rows are newer.
    entries = {}
    for table in tables:
        for namespace, entry_key, payload in bind.execute(sa.text(
                f'SELECT namespace, entry_key, payload FROM {table}')):
            entries[(namespace, entry_key)] = payload
    if entries:
        # Export (marker/tombstones excluded: this release's records,
        # not PTB state) and verify BEFORE dropping; a refusal here
        # leaves every table untouched. While the Redis baseline was
        # never imported, merge the state still in Redis under the
        # PostgreSQL snapshot instead of wiping it.
        _export_to_redis(
            {key: payload for key, payload in entries.items()
             if key[0] not in (_MARKER_NAMESPACE, _TOMBSTONE_NAMESPACE)},
            merge_baseline=_baseline_pending(entries),
            tombstones={key for (namespace, key) in entries
                        if namespace == _TOMBSTONE_NAMESPACE})
    for table in tables:
        op.drop_table(table)
