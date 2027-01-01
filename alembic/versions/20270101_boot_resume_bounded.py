"""Bounded boot resume: trusted verification horizon + batch index.

Adds the persisted point's verified horizon columns (NULL on
existing rows, so the first boot after upgrade verifies in full
once and records it) and the composite index boot verification
and recovery use to read one batch in position order.  On
PostgreSQL the index builds CONCURRENTLY (same pattern as
20261228_resource_db_indexes) so the entrypoint migration never
blocks writes on the growing event log; a failed concurrent build
is re-runnable because any leftover index of the name drops first.

Revision ID: 20270101_boot_resume_bounded
Revises: 20261231_progress_checkpoints
"""
import hashlib

from alembic import op
import sqlalchemy as sa

revision = '20270101_boot_resume_bounded'
down_revision = '20261231_progress_checkpoints'
branch_labels = None
depends_on = None

INDEXES = (
    ('ix_market_event_log_scope_batch_position', 'market_event_log',
     ('venue', 'market', 'symbol', 'batch_seq', 'position')),
    ('ix_evaluation_deposit_scope_start',
     'evaluation_interval_deposits',
     ('venue', 'market', 'symbol', 'interval_start_agg_id')),
    ('ix_evidence_manifest_scope_id', 'evidence_manifests',
     ('venue', 'market', 'symbol', 'id')),
    ('ix_evidence_manifest_scope_status_start', 'evidence_manifests',
     ('venue', 'market', 'symbol', 'status',
      'interval_start_agg_id')),
)


def _add_column_if_missing(table, column) -> None:
    """Idempotent ADD COLUMN: this migration's autocommit_block
    (concurrent indexes below) commits the column adds before the
    revision is stamped, so a lock/statement-timeout failure in
    the index phase -- retried bounded by alembic/env.py -- would
    otherwise re-run into DuplicateColumn and never converge.
    Semantics unchanged: same column, type and nullability."""
    bind = op.get_bind()
    existing = {c['name'] for c in
                sa.inspect(bind).get_columns(table)}
    if column.name not in existing:
        op.add_column(table, column)


def _drop_column_if_present(table, name) -> None:
    bind = op.get_bind()
    existing = {c['name'] for c in
                sa.inspect(bind).get_columns(table)}
    if name in existing:
        op.drop_column(table, name)


def _declared_timeout_seconds(name, default) -> int:
    import os
    try:
        return max(1, int(os.environ.get(name, '') or default))
    except ValueError:
        return default


def _apply_session_timeouts() -> None:
    """Declared lock/statement bounds, SESSION level.

    SET LOCAL dies at the first commit inside the migration run,
    and this revision's autocommit_block (CREATE INDEX
    CONCURRENTLY) is exactly such a commit: with only SET LOCAL
    the concurrent-index phase ran under the provider's undeclared
    defaults, so a lock wait there could fall through to a
    minutes-long statement timeout instead of failing named in
    seconds (deploy #0ac2c7dc; reviewer 20793 blocker 1).
    SESSION level survives every commit in the run, including the
    autocommit phase; it is re-applied explicitly inside that
    phase as well.  The migration connection is dedicated
    (NullPool in alembic/env.py) and env.py RESETs both settings
    after a successful run, so nothing leaks to a pooled client.
    Values are the same declared env bounds env.py uses."""
    if op.get_bind().dialect.name != 'postgresql':
        return
    lock_s = _declared_timeout_seconds(
        'CG_MIGRATION_LOCK_TIMEOUT_SECONDS', 10)
    statement_s = _declared_timeout_seconds(
        'CG_MIGRATION_STATEMENT_TIMEOUT_SECONDS', 240)
    op.execute(f"SET SESSION lock_timeout = '{lock_s}s'")
    op.execute(
        f"SET SESSION statement_timeout = '{statement_s}s'")


def upgrade() -> None:
    # Session-level declared bounds for the whole revision,
    # including the autocommit concurrent-index phase below
    # (SET LOCAL would die at that phase's first commit).
    _apply_session_timeouts()
    _add_column_if_missing(
        'path_progress_checkpoints',
        sa.Column('verified_batch_seq', sa.BigInteger(),
                  nullable=True))
    _add_column_if_missing(
        'path_progress_checkpoints',
        sa.Column('verified_event_total', sa.BigInteger(),
                  nullable=True))
    _add_column_if_missing(
        'path_progress_checkpoints',
        sa.Column('verified_head_fingerprint',
                  sa.String(64), nullable=True))
    _add_column_if_missing(
        'path_progress_checkpoints',
        sa.Column('verified_fingerprint', sa.String(64),
                  nullable=True))
    # anchored_id_max becomes the cumulative running maximum; an
    # anchor written by older code after a late refill may hold
    # only that batch's local max.  Repair from heads (and rebind
    # the anchor fingerprint) -- but a partial earlier run may
    # already have installed the anchor guard trigger while the
    # repair itself never completed (the autocommit index phase
    # commits columns/triggers before the revision is stamped),
    # and the guard rejects exactly this same-seq repair UPDATE
    # (anchored_id_max/anchor_fingerprint change at equal
    # anchored_batch_seq -> 55000), so a re-run would never
    # converge (reviewer 20793 blocker 2).  Drop the guard first;
    # the trigger DDL below recreates it after the repair, in the
    # same transaction, so a failure anywhere here rolls the drop
    # back with everything else and the guard is never absent in
    # a committed state.
    if op.get_bind().dialect.name == 'postgresql':
        op.execute(
            'DROP TRIGGER IF EXISTS trg_market_event_anchor_guard '
            'ON market_event_log_anchor')
    _bind = op.get_bind()
    _anchors = _bind.execute(sa.text(
        'SELECT venue, market, symbol, anchored_batch_seq, '
        'anchored_head_fingerprint, anchored_id_max, '
        'anchored_event_total, prev_anchor_fingerprint '
        'FROM market_event_log_anchor')).fetchall()
    for _a in _anchors:
        _true_max = _bind.execute(sa.text(
            'SELECT MAX(id_max) FROM market_event_batch_head '
            'WHERE venue=:v AND market=:m AND symbol=:s '
            'AND batch_seq <= :seq'),
            {'v': _a[0], 'm': _a[1], 's': _a[2],
             'seq': _a[3]}).scalar()
        if _true_max is not None and int(_true_max) > int(_a[5]):
            _canonical = '|'.join([
                'event_log_anchor', _a[0], _a[1], _a[2], str(_a[3]),
                _a[4], str(int(_true_max)), str(_a[6]), _a[7] or ''])
            _bind.execute(sa.text(
                'UPDATE market_event_log_anchor '
                'SET anchored_id_max=:mx, anchor_fingerprint=:fp '
                'WHERE venue=:v AND market=:m AND symbol=:s'),
                {'mx': int(_true_max),
                 'fp': hashlib.sha256(
                     _canonical.encode()).hexdigest(),
                 'v': _a[0], 'm': _a[1], 's': _a[2]})
    if op.get_bind().dialect.name == 'postgresql':
        op.execute("\nCREATE OR REPLACE FUNCTION cg_market_event_log_immutable()\nRETURNS trigger AS $$\nBEGIN\n    IF TG_OP = 'DELETE' THEN\n        RAISE EXCEPTION 'market_event_log_append_only'\n            USING ERRCODE = '55000';\n    END IF;\n    IF NEW.id IS DISTINCT FROM OLD.id\n       OR NEW.venue IS DISTINCT FROM OLD.venue\n       OR NEW.market IS DISTINCT FROM OLD.market\n       OR NEW.symbol IS DISTINCT FROM OLD.symbol\n       OR NEW.agg_id IS DISTINCT FROM OLD.agg_id\n       OR NEW.price IS DISTINCT FROM OLD.price\n       OR NEW.qty IS DISTINCT FROM OLD.qty\n       OR NEW.event_time_ms IS DISTINCT FROM OLD.event_time_ms\n       OR NEW.receive_time_ms IS DISTINCT FROM OLD.receive_time_ms\n       OR NEW.sequence_state IS DISTINCT FROM OLD.sequence_state\n       OR NEW.window_n IS DISTINCT FROM OLD.window_n\n       OR NEW.low IS DISTINCT FROM OLD.low\n       OR NEW.high IS DISTINCT FROM OLD.high\n       OR NEW.event_time_end_ms IS DISTINCT FROM OLD.event_time_end_ms\n       OR NEW.legs_json IS DISTINCT FROM OLD.legs_json\n       OR NEW.fingerprint IS DISTINCT FROM OLD.fingerprint\n       OR NEW.batch_seq IS DISTINCT FROM OLD.batch_seq\n       OR NEW.position IS DISTINCT FROM OLD.position THEN\n        RAISE EXCEPTION 'market_event_log_payload_immutable'\n            USING ERRCODE = '55000';\n    END IF;\n    IF NEW.sources IS DISTINCT FROM OLD.sources AND NOT (string_to_array(OLD.sources, '+') <@ string_to_array(NEW.sources, '+') AND string_to_array(NEW.sources, '+') <@ ARRAY['live','backfill']) THEN RAISE EXCEPTION 'market_event_log_sources_not_monotonic' USING ERRCODE = '55000'; END IF;\n    RETURN NEW;\nEND;\n$$ LANGUAGE plpgsql;\nDROP TRIGGER IF EXISTS trg_market_event_log_immutable\n    ON market_event_log;\nCREATE TRIGGER trg_market_event_log_immutable\n    BEFORE UPDATE OR DELETE ON market_event_log\n    FOR EACH ROW EXECUTE FUNCTION cg_market_event_log_immutable();\nCREATE OR REPLACE FUNCTION cg_market_event_log_no_truncate() RETURNS trigger AS $$ BEGIN RAISE EXCEPTION 'market_event_log_append_only' USING ERRCODE = '55000'; END; $$ LANGUAGE plpgsql;\nDROP TRIGGER IF EXISTS trg_market_event_log_no_truncate ON market_event_log;\nCREATE TRIGGER trg_market_event_log_no_truncate BEFORE TRUNCATE ON market_event_log FOR EACH STATEMENT EXECUTE FUNCTION cg_market_event_log_no_truncate();\n")
        op.execute("\nCREATE OR REPLACE FUNCTION cg_market_event_head_immutable()\nRETURNS trigger AS $$\nBEGIN\n    RAISE EXCEPTION 'market_event_batch_head_append_only'\n        USING ERRCODE = '55000';\nEND;\n$$ LANGUAGE plpgsql;\nDROP TRIGGER IF EXISTS trg_market_event_head_immutable\n    ON market_event_batch_head;\nCREATE TRIGGER trg_market_event_head_immutable\n    BEFORE UPDATE OR DELETE ON market_event_batch_head\n    FOR EACH ROW EXECUTE FUNCTION cg_market_event_head_immutable();\nDROP TRIGGER IF EXISTS trg_market_event_head_no_truncate\n    ON market_event_batch_head;\nCREATE TRIGGER trg_market_event_head_no_truncate\n    BEFORE TRUNCATE ON market_event_batch_head\n    FOR EACH STATEMENT\n    EXECUTE FUNCTION cg_market_event_head_immutable();\nCREATE OR REPLACE FUNCTION cg_market_event_anchor_guard()\nRETURNS trigger AS $$\nBEGIN\n    IF TG_OP = 'DELETE' THEN\n        RAISE EXCEPTION 'market_event_log_anchor_append_only'\n            USING ERRCODE = '55000';\n    END IF;\n    IF NEW.venue IS DISTINCT FROM OLD.venue\n       OR NEW.market IS DISTINCT FROM OLD.market\n       OR NEW.symbol IS DISTINCT FROM OLD.symbol\n       OR NEW.anchored_batch_seq < OLD.anchored_batch_seq\n       OR NEW.anchored_id_max < OLD.anchored_id_max\n       OR NEW.anchored_event_total < OLD.anchored_event_total\n       OR (NEW.anchored_batch_seq = OLD.anchored_batch_seq AND (NEW.anchored_head_fingerprint IS DISTINCT FROM OLD.anchored_head_fingerprint OR NEW.anchored_id_max IS DISTINCT FROM OLD.anchored_id_max OR NEW.anchored_event_total IS DISTINCT FROM OLD.anchored_event_total OR NEW.anchor_fingerprint IS DISTINCT FROM OLD.anchor_fingerprint OR NEW.prev_anchor_fingerprint IS DISTINCT FROM OLD.prev_anchor_fingerprint)) OR (NEW.anchored_batch_seq > OLD.anchored_batch_seq\n           AND NEW.prev_anchor_fingerprint\n               IS DISTINCT FROM OLD.anchor_fingerprint) THEN\n        RAISE EXCEPTION 'market_event_log_anchor_not_monotonic'\n            USING ERRCODE = '55000';\n    END IF;\n    RETURN NEW;\nEND;\n$$ LANGUAGE plpgsql;\nDROP TRIGGER IF EXISTS trg_market_event_anchor_guard\n    ON market_event_log_anchor;\nCREATE TRIGGER trg_market_event_anchor_guard\n    BEFORE UPDATE OR DELETE ON market_event_log_anchor\n    FOR EACH ROW EXECUTE FUNCTION cg_market_event_anchor_guard();\nDROP TRIGGER IF EXISTS trg_market_event_anchor_no_truncate\n    ON market_event_log_anchor;\nCREATE TRIGGER trg_market_event_anchor_no_truncate\n    BEFORE TRUNCATE ON market_event_log_anchor\n    FOR EACH STATEMENT EXECUTE FUNCTION cg_market_event_anchor_guard();\n")
        op.execute("\nCREATE OR REPLACE FUNCTION cg_market_event_log_insert_guard()\nRETURNS trigger AS $$\nBEGIN\n    IF EXISTS (SELECT 1 FROM market_event_batch_head\n               WHERE venue = NEW.venue AND market = NEW.market\n                 AND symbol = NEW.symbol\n                 AND batch_seq = NEW.batch_seq AND xmin::text <> (txid_current() & 4294967295)::text) THEN\n        RAISE EXCEPTION 'market_event_log_insert_into_sealed_batch'\n            USING ERRCODE = '55000';\n    END IF;\n    RETURN NEW;\nEND;\n$$ LANGUAGE plpgsql;\nDROP TRIGGER IF EXISTS trg_market_event_log_insert_guard\n    ON market_event_log;\nCREATE TRIGGER trg_market_event_log_insert_guard\n    BEFORE INSERT ON market_event_log\n    FOR EACH ROW EXECUTE FUNCTION cg_market_event_log_insert_guard();\nCREATE OR REPLACE FUNCTION cg_market_event_head_insert_guard()\nRETURNS trigger AS $$\nBEGIN\n    IF EXISTS (SELECT 1 FROM market_event_log_anchor\n               WHERE venue = NEW.venue AND market = NEW.market\n                 AND symbol = NEW.symbol\n                 AND anchored_batch_seq >= NEW.batch_seq) THEN\n        RAISE EXCEPTION 'market_event_batch_head_insert_sealed'\n            USING ERRCODE = '55000';\n    END IF;\n    RETURN NEW;\nEND;\n$$ LANGUAGE plpgsql;\nDROP TRIGGER IF EXISTS trg_market_event_head_insert_guard\n    ON market_event_batch_head;\nCREATE TRIGGER trg_market_event_head_insert_guard\n    BEFORE INSERT ON market_event_batch_head\n    FOR EACH ROW EXECUTE FUNCTION cg_market_event_head_insert_guard();\n")
        with op.get_context().autocommit_block():
            # Explicit re-apply inside the autocommit phase: the
            # bounds in force for CREATE INDEX CONCURRENTLY are
            # the declared ones, never provider defaults left by
            # a SET LOCAL that died at this block's entry commit.
            _apply_session_timeouts()
            for name, table, columns in INDEXES:
                op.execute(f'DROP INDEX IF EXISTS {name}')
                op.execute(
                    f'CREATE INDEX CONCURRENTLY {name} '
                    f'ON {table} ({", ".join(columns)})')
    else:
        for name, table, columns in INDEXES:
            op.create_index(name, table, list(columns))


def downgrade() -> None:
    _apply_session_timeouts()
    if op.get_bind().dialect.name == 'postgresql':
        op.execute(
            'DROP TRIGGER IF EXISTS trg_market_event_log_immutable '
            'ON market_event_log')
        for _trigger, _table in (
                ('trg_market_event_log_insert_guard',
                 'market_event_log'),
                ('trg_market_event_head_insert_guard',
                 'market_event_batch_head'),
                ('trg_market_event_head_immutable',
                 'market_event_batch_head'),
                ('trg_market_event_head_no_truncate',
                 'market_event_batch_head'),
                ('trg_market_event_anchor_guard',
                 'market_event_log_anchor'),
                ('trg_market_event_anchor_no_truncate',
                 'market_event_log_anchor')):
            op.execute(
                f'DROP TRIGGER IF EXISTS {_trigger} ON {_table}')
        op.execute(
            'DROP FUNCTION IF EXISTS '
            'cg_market_event_log_insert_guard()')
        op.execute(
            'DROP FUNCTION IF EXISTS '
            'cg_market_event_head_insert_guard()')
        op.execute(
            'DROP FUNCTION IF EXISTS '
            'cg_market_event_head_immutable()')
        op.execute(
            'DROP FUNCTION IF EXISTS cg_market_event_anchor_guard()')
        op.execute(
            'DROP TRIGGER IF EXISTS '
            'trg_market_event_log_no_truncate ON market_event_log')
        op.execute(
            'DROP FUNCTION IF EXISTS '
            'cg_market_event_log_no_truncate()')
        op.execute(
            'DROP FUNCTION IF EXISTS '
            'cg_market_event_log_immutable()')
        with op.get_context().autocommit_block():
            _apply_session_timeouts()
            for name, _table, _columns in reversed(INDEXES):
                op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS {name}')
    else:
        for name, table, _columns in reversed(INDEXES):
            op.drop_index(name, table_name=table)
    _drop_column_if_present('path_progress_checkpoints',
                            'verified_fingerprint')
    _drop_column_if_present('path_progress_checkpoints',
                            'verified_head_fingerprint')
    _drop_column_if_present('path_progress_checkpoints',
                            'verified_event_total')
    _drop_column_if_present('path_progress_checkpoints',
                            'verified_batch_seq')
