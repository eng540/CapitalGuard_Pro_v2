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
- downgrade with entries (main and/or legacy archive): if the marker
  says the pre-transition Redis baseline was never imported into
  PostgreSQL (``redis_baseline`` pending, a legacy marker, or
  marker-only state), that baseline -- until then existing ONLY in
  Redis -- is first preserved DURABLY in PostgreSQL, in its own
  transaction on a separate connection, fenced against the Core
  writer (LOCK TABLE ... IN ACCESS EXCLUSIVE MODE): every Redis
  entry PostgreSQL does not already hold is inserted (PostgreSQL
  entries win per entry, outage deletions recorded as tombstone
  rows stay deleted), the marker flips to imported, tombstones are
  dropped, and that preservation is COMMITTED before any Redis key
  is deleted. Then the migration transaction fences the Core writer
  the same way before its snapshot SELECT, held until the DROP
  commits -- so no Core commit can land between snapshot and drop
  and vanish; a writer blocked by the fence fails loudly on the
  dropped table instead of committing into the gap. That snapshot
  is now the whole state, so the export never merges from Redis
  in memory and can never wipe the original user/chat/bot/callback keys with
  an empty or partial snapshot. A failed export (Redis does not
  roll back MULTI/EXEC command errors, so deletes can land while
  writes fail) therefore loses nothing: PostgreSQL already holds
  the baseline entries, and a retried downgrade exports that
  complete snapshot instead of merging from a depleted Redis and
  succeeding falsely. Once the baseline was imported, PostgreSQL is
  likewise the whole state and no merge happens, so entries deleted
  there cannot resurrect from stale Redis. Then export every entry
  to Redis in the exact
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
  failed export is harmless for the same reason: PostgreSQL --
  baseline included, by the committed preservation above -- remains
  authoritative and a retried downgrade re-exports it wholesale.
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
    downgrade must preserve it in PostgreSQL (committed) before
    exporting over the Redis keys."""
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


def _redis_client_or_refuse():
    """A pinged Redis client, or a refusal that drops nothing."""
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
        return client
    except Exception as exc:
        # Type only: the URL can embed credentials.
        raise RuntimeError(
            'Telegram persistence downgrade refused: Redis did not '
            f'answer ({type(exc).__name__}), so state cannot be '
            'exported where the previous release reads it; state left '
            'in PostgreSQL, nothing dropped.') from exc


def _read_redis_baseline(client):
    """The pre-transition state still only in Redis, as
    {(namespace, entry_key): payload_text}. A payload or field that
    is not UTF-8 text cannot be preserved in the PostgreSQL text
    column, so the downgrade refuses BEFORE any Redis key is
    deleted instead of losing it."""
    baseline = {}
    try:
        for namespace, key in _PLAIN_KEYS.items():
            existing = client.get(key)
            if existing is not None:
                baseline[(namespace, '')] = existing.decode('utf-8')
        for namespace, key in _HASH_KEYS.items():
            for field, data in client.hgetall(key).items():
                name = (field.decode('utf-8')
                        if isinstance(field, bytes) else str(field))
                baseline[(namespace, name)] = data.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise RuntimeError(
            'Telegram persistence downgrade refused: a Redis baseline '
            'entry is not UTF-8 text and cannot be preserved in '
            'PostgreSQL; Redis keys untouched, nothing dropped.') from exc
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(
            'Telegram persistence downgrade refused: Redis did not '
            f'answer ({type(exc).__name__}) while reading the '
            'baseline; Redis keys untouched, nothing dropped.') from exc
    return baseline


# The app codec's dict encoding of the imported marker, built here
# without importing app code into the migration (same shape
# _baseline_pending parses).
_IMPORTED_MARKER_PAYLOAD = json.dumps(
    {'__type__': 'dict',
     'items': [['backend', 'postgresql'], ['sticky', True],
               ['redis_baseline', 'imported']]},
    separators=(',', ':'))


def _preserve_baseline_in_postgres(bind, tables):
    """Durably preserve the Redis-only baseline in PostgreSQL and
    COMMIT it, before any Redis key is deleted.

    Runs in its OWN transaction on a separate connection, fenced
    against the Core writer, so the commit is independent of the
    migration transaction: baseline entries PostgreSQL does not
    already hold (main over archive) and no tombstone deleted are
    inserted into the main table (the archive if that is all that
    exists), the marker flips to imported, and tombstones are
    dropped. That commit is the point: the preservation survives a
    failed export -- Redis MULTI/EXEC does not roll back command
    errors, so deletes can land while writes fail -- and a retried
    downgrade then exports the complete PostgreSQL snapshot instead
    of merging from a depleted Redis. The caller then fences and
    snapshots in the migration transaction, so a Core write or
    deletion landing after this commit is in that snapshot (or
    blocks on that fence) exactly as before. No entries, or a
    baseline already imported, preserves nothing and never touches
    Redis; a Redis read failure raises before any write, leaving
    both stores untouched."""
    dialect = bind.dialect.name
    with bind.engine.begin() as preserve:
        if dialect == 'postgresql':
            # Fail loudly instead of deadlocking against a lock the
            # migration transaction itself may already hold.
            preserve.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
        for statement in _writer_fence_statements(dialect, tables):
            preserve.execute(sa.text(statement))
        entries = {}
        for table in tables:
            for namespace, entry_key, payload in preserve.execute(sa.text(
                    f'SELECT namespace, entry_key, payload FROM {table}')):
                entries[(namespace, entry_key)] = payload
        if not entries or not _baseline_pending(entries):
            return
        baseline = _read_redis_baseline(_redis_client_or_refuse())
        tombstones = {key for (namespace, key) in entries
                      if namespace == _TOMBSTONE_NAMESPACE}
        target = ('telegram_persistence_entries'
                  if 'telegram_persistence_entries' in tables
                  else 'telegram_persistence_entries_archive')
        for (namespace, entry_key), payload in baseline.items():
            if ((namespace, entry_key) in entries
                    or f'{namespace}:{entry_key}' in tombstones):
                continue  # PostgreSQL wins; deletions stay deleted.
            if dialect == 'postgresql':
                statement = (
                    f'INSERT INTO {target} (namespace, entry_key, payload)'
                    ' VALUES (:namespace, :entry_key, :payload)'
                    ' ON CONFLICT (namespace, entry_key) DO NOTHING')
            elif dialect == 'sqlite':
                statement = (
                    f'INSERT OR IGNORE INTO {target}'
                    ' (namespace, entry_key, payload)'
                    ' VALUES (:namespace, :entry_key, :payload)')
            else:
                statement = (
                    f'INSERT INTO {target} (namespace, entry_key, payload)'
                    ' VALUES (:namespace, :entry_key, :payload)')
            preserve.execute(sa.text(statement),
                             {'namespace': namespace,
                              'entry_key': entry_key, 'payload': payload})
        if dialect == 'postgresql':
            preserve.execute(sa.text(
                f'INSERT INTO {target} (namespace, entry_key, payload)'
                ' VALUES (:namespace, :entry_key, :payload)'
                ' ON CONFLICT (namespace, entry_key)'
                ' DO UPDATE SET payload = EXCLUDED.payload'),
                {'namespace': _MARKER_NAMESPACE, 'entry_key': 'selection',
                 'payload': _IMPORTED_MARKER_PAYLOAD})
        elif dialect == 'sqlite':
            preserve.execute(sa.text(
                f'INSERT OR REPLACE INTO {target}'
                ' (namespace, entry_key, payload)'
                ' VALUES (:namespace, :entry_key, :payload)'),
                {'namespace': _MARKER_NAMESPACE, 'entry_key': 'selection',
                 'payload': _IMPORTED_MARKER_PAYLOAD})
        else:
            updated = preserve.execute(sa.text(
                f'UPDATE {target} SET payload = :payload'
                ' WHERE namespace = :namespace'
                ' AND entry_key = :entry_key'),
                {'namespace': _MARKER_NAMESPACE, 'entry_key': 'selection',
                 'payload': _IMPORTED_MARKER_PAYLOAD})
            if not updated.rowcount:
                preserve.execute(sa.text(
                    f'INSERT INTO {target} (namespace, entry_key, payload)'
                    ' VALUES (:namespace, :entry_key, :payload)'),
                    {'namespace': _MARKER_NAMESPACE,
                     'entry_key': 'selection',
                     'payload': _IMPORTED_MARKER_PAYLOAD})
        for table in tables:
            preserve.execute(sa.text(
                f'DELETE FROM {table} WHERE namespace = :namespace'),
                {'namespace': _TOMBSTONE_NAMESPACE})
        # Context exit commits: durable before any Redis delete.


def _export_to_redis(entries):
    """Write entries where the previous release reads them, verified.

    entries: {(namespace, entry_key): payload_text}, marker and
    tombstones excluded by the caller, and already the WHOLE state:
    a pending Redis baseline is preserved into PostgreSQL and
    committed before this is called, so nothing is merged from
    Redis here and a failed export can be retried from the complete
    PostgreSQL snapshot. Raises (refusing the downgrade) when Redis
    is unavailable, an entry's namespace has no old-release layout,
    or the read-back does not match exactly.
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
    client = _redis_client_or_refuse()
    try:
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

    def fenced_snapshot():
        # Fence the Core writer BEFORE the snapshot, held by this
        # transaction until the DROP below commits: no commit can
        # land between SELECT and DROP and be lost.
        for statement in _writer_fence_statements(bind.dialect.name, tables):
            bind.execute(sa.text(statement))
        # Legacy archive first, main table over it: main rows newer.
        snapshot = {}
        for table in tables:
            for namespace, entry_key, payload in bind.execute(sa.text(
                    f'SELECT namespace, entry_key, payload FROM {table}')):
                snapshot[(namespace, entry_key)] = payload
        return snapshot

    # The pre-transition baseline may exist only in Redis. Preserve
    # it in PostgreSQL and COMMIT it (its own fenced transaction)
    # before any Redis key is deleted; the fenced snapshot below is
    # then the whole state. A failed export after this point loses
    # nothing and a retry exports this complete snapshot, never a
    # merge from depleted Redis.
    _preserve_baseline_in_postgres(bind, tables)
    entries = fenced_snapshot()
    if entries and _baseline_pending(entries):
        raise RuntimeError(
            'Telegram persistence downgrade refused: the Redis '
            'baseline could not be preserved in PostgreSQL; '
            'Redis keys untouched, nothing dropped.')
    if entries:
        # Export (marker/tombstones excluded: this release's records,
        # not PTB state) and verify BEFORE dropping; a refusal here
        # leaves every table -- baseline included -- untouched.
        _export_to_redis(
            {key: payload for key, payload in entries.items()
             if key[0] not in (_MARKER_NAMESPACE, _TOMBSTONE_NAMESPACE)})
    for table in tables:
        op.drop_table(table)
