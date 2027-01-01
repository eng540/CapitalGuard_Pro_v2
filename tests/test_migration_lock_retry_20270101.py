"""Migration lock hardening (deploy #0ac2c7dc crash loop).

Unit: bounded retry classification/backoff/named exhaustion.
Real PostgreSQL (skipped unless CG_TEST_PG_URL is a local cg_test*
database on the cluster named by CG_TEST_PG_CLUSTER_ID, same guard
as test_pg_migrations_roundtrip): a held lock that releases lets
the head migration succeed through retries; a permanent lock
fails named within the bounded budget, never an endless loop.

Reviewer 20793 blockers, same file: the declared lock/statement
timeouts are in force inside the autocommit CREATE INDEX
CONCURRENTLY phase (recorded by an event trigger in that phase,
and proven by 55P03/57014 failures raised there); the anchor
repair converges when the guard trigger is already installed but
the repair never completed; and the exact partial production
state (verified_* columns + anchor/triggers installed + a subset
of the indexes + no head row in alembic_version) completes every
remaining step, stamps the revision, and a second run is a no-op.
CI runs this file in the PostgreSQL integration step with a
no-skip guard, so a skip there is a failure, not a silent pass.
"""
import os
import threading
import time
from pathlib import Path

import pytest

from capitalguard.infrastructure.db.migration_retry import (
    is_retryable_lock_error, run_migration_with_lock_retry,
    sqlstate_of)

ROOT = Path(__file__).resolve().parents[1]


class _DriverError(Exception):
    def __init__(self, sqlstate):
        super().__init__(f"driver error {sqlstate}")
        self.sqlstate = sqlstate


class _WrappedError(Exception):
    def __init__(self, orig):
        super().__init__("wrapped")
        self.orig = orig


def test_sqlstate_walks_wrapped_chain():
    assert sqlstate_of(_WrappedError(_DriverError("55P03"))) == "55P03"
    assert is_retryable_lock_error(_WrappedError(_DriverError("57014")))
    assert not is_retryable_lock_error(_DriverError("42P01"))
    assert not is_retryable_lock_error(ValueError("boom"))


def test_transient_lock_then_success():
    calls = []
    logs = []

    def run_once():
        calls.append(1)
        if len(calls) < 3:
            raise _WrappedError(_DriverError("55P03"))
        return "migrated"

    result = run_migration_with_lock_retry(
        run_once, attempts=4, backoff_seconds=0.01,
        sleep=lambda s: None, log=lambda *a, **k: logs.append(a[0]))
    assert result == "migrated"
    assert len(calls) == 3
    assert len(logs) == 2
    assert all("blocked by another session's lock" in line
               for line in logs)


def test_permanent_lock_fails_named_bounded():
    calls = []
    logs = []

    def run_once():
        calls.append(1)
        raise _DriverError("55P03")

    with pytest.raises(_DriverError):
        run_migration_with_lock_retry(
            run_once, attempts=3, backoff_seconds=0.01,
            sleep=lambda s: None,
            log=lambda *a, **k: logs.append(a[0]))
    assert len(calls) == 3
    assert "giving up named" in logs[-1]
    assert "3 bounded attempt" in logs[-1]


def test_non_lock_error_never_retries():
    calls = []

    def run_once():
        calls.append(1)
        raise _DriverError("42P01")

    with pytest.raises(_DriverError):
        run_migration_with_lock_retry(
            run_once, attempts=4, backoff_seconds=0.01,
            sleep=lambda s: None, log=lambda *a, **k: None)
    assert len(calls) == 1


# --- real PostgreSQL lock proofs -------------------------------------

from tests.test_pg_migrations_roundtrip import (  # noqa: E402
    URL, _is_local, _parse)

DBNAME, _HOST = _parse(URL)
pytestmark_pg = pytest.mark.skipif(
    not (URL.startswith("postgresql") and DBNAME.startswith("cg_test")
         and _is_local(_HOST)),
    reason="set CG_TEST_PG_URL to a local cg_test* PostgreSQL database")


@pytest.fixture()
def pg_cfg(monkeypatch):
    from alembic.config import Config
    from sqlalchemy import create_engine, text

    monkeypatch.setenv("DATABASE_URL", URL.replace("psycopg2", "psycopg"))
    monkeypatch.setenv("CG_MIGRATION_LOCK_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("CG_MIGRATION_LOCK_BACKOFF_SECONDS", "0.2")
    eng = create_engine(URL)
    with eng.connect() as c:
        actual = str(c.execute(text(
            "select system_identifier from pg_control_system()"
        )).scalar())
    if not os.environ.get("CG_TEST_PG_CLUSTER_ID") or \
            actual != os.environ["CG_TEST_PG_CLUSTER_ID"]:
        eng.dispose()
        pytest.skip("CG_TEST_PG_CLUSTER_ID must equal the disposable "
                    "cluster (refusing to drop schema)")
    with eng.begin() as c:
        c.execute(text("DROP SCHEMA public CASCADE"))
        c.execute(text("CREATE SCHEMA public"))
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    yield cfg, eng
    eng.dispose()


def _hold_lock(eng, release_after=None):
    """Hold ACCESS SHARE on path_progress_checkpoints in an open
    transaction (what any live reader/writer transaction holds),
    blocking the migration's ACCESS EXCLUSIVE.  Returns
    (connection, release_callable)."""
    from sqlalchemy import text

    conn = eng.connect()
    conn.execute(text(
        "LOCK TABLE path_progress_checkpoints IN ACCESS SHARE MODE"))
    if release_after is not None:
        timer = threading.Timer(release_after, conn.close)
        timer.daemon = True
        timer.start()
    return conn


@pytestmark_pg
def test_head_migration_succeeds_after_lock_releases(
        pg_cfg, monkeypatch, capsys):
    from alembic import command
    from sqlalchemy import inspect

    cfg, eng = pg_cfg
    monkeypatch.setenv("CG_MIGRATION_LOCK_ATTEMPTS", "8")
    command.upgrade(cfg, "20261231_progress_checkpoints")
    holder = _hold_lock(eng, release_after=2.5)
    try:
        started = time.monotonic()
        command.upgrade(cfg, "head")
        elapsed = time.monotonic() - started
    finally:
        holder.close()
    columns = {c["name"] for c in
               inspect(eng).get_columns("path_progress_checkpoints")}
    assert "verified_batch_seq" in columns
    assert elapsed < 30
    assert "blocked by another session's lock" in capsys.readouterr().out


@pytestmark_pg
def test_head_migration_permanent_lock_fails_named_bounded(
        pg_cfg, monkeypatch, capsys):
    from alembic import command
    from sqlalchemy.exc import OperationalError

    cfg, eng = pg_cfg
    monkeypatch.setenv("CG_MIGRATION_LOCK_ATTEMPTS", "2")
    command.upgrade(cfg, "20261231_progress_checkpoints")
    holder = _hold_lock(eng)
    try:
        started = time.monotonic()
        with pytest.raises(OperationalError):
            command.upgrade(cfg, "head")
        elapsed = time.monotonic() - started
    finally:
        holder.close()
    # 2 attempts x 1s lock_timeout + 0.2s backoff, with slack:
    # bounded named failure, not the deploy crash loop.
    assert elapsed < 20
    assert "giving up named" in capsys.readouterr().out


# --- reviewer 20793: autocommit-phase bounds, anchor order, -------
# --- partial production state -------------------------------------

PREV_REVISION = "20261231_progress_checkpoints"
HEAD_REVISION = "20270101_boot_resume_bounded"
HEAD_INDEXES = (
    "ix_market_event_log_scope_batch_position",
    "ix_evaluation_deposit_scope_start",
    "ix_evidence_manifest_scope_id",
    "ix_evidence_manifest_scope_status_start",
)
HEAD_TRIGGERS = (
    "trg_market_event_log_immutable",
    "trg_market_event_log_no_truncate",
    "trg_market_event_head_immutable",
    "trg_market_event_head_no_truncate",
    "trg_market_event_anchor_guard",
    "trg_market_event_anchor_no_truncate",
    "trg_market_event_log_insert_guard",
    "trg_market_event_head_insert_guard",
)
# Anchor seed: heads prove the cumulative max at seq 2 is 250,
# while the anchor row holds only a local max of 100, so the head
# migration's repair must raise anchored_id_max 100 -> 250 and
# rebind anchor_fingerprint to the canonical value for 250.
ANCHOR_SCOPE = ("binance", "futures", "BTCUSDT")
ANCHOR_HEAD_FP = "h" * 64
ANCHOR_TOTAL = 7


def _anchor_fingerprint(anchored_id_max):
    import hashlib

    canonical = "|".join([
        "event_log_anchor", *ANCHOR_SCOPE, "2", ANCHOR_HEAD_FP,
        str(anchored_id_max), str(ANCHOR_TOTAL), ""])
    return hashlib.sha256(canonical.encode()).hexdigest()


def _seed_anchor_needing_repair(eng):
    from sqlalchemy import text

    with eng.begin() as c:
        for seq, id_max in ((1, 100), (2, 250)):
            c.execute(text(
                "INSERT INTO market_event_batch_head (venue, market,"
                " symbol, batch_seq, id_min, id_max, event_count,"
                " fingerprint, prev_fingerprint, created_at) VALUES"
                " (:v, :m, :s, :seq, :lo, :hi, 1, :fp, '', now())"),
                {"v": ANCHOR_SCOPE[0], "m": ANCHOR_SCOPE[1],
                 "s": ANCHOR_SCOPE[2], "seq": seq,
                 "lo": id_max - 9, "hi": id_max, "fp": "f" * 64})
        c.execute(text(
            "INSERT INTO market_event_log_anchor (venue, market,"
            " symbol, anchored_batch_seq, anchored_head_fingerprint,"
            " anchored_id_max, anchored_event_total,"
            " anchor_fingerprint, prev_anchor_fingerprint,"
            " updated_at) VALUES (:v, :m, :s, 2, :hfp, 100, :tot,"
            " :fp, '', now())"),
            {"v": ANCHOR_SCOPE[0], "m": ANCHOR_SCOPE[1],
             "s": ANCHOR_SCOPE[2], "hfp": ANCHOR_HEAD_FP,
             "tot": ANCHOR_TOTAL, "fp": _anchor_fingerprint(100)})


def _stage_partial_head_state(cfg, eng, drop_indexes=()):
    """Stage the exact partial state a failed head run leaves in
    production, using the real migration and real triggers:
    upgrade to head once, then revert only the pieces a crash in
    the autocommit index phase would not have committed --
    alembic_version back to the previous revision (no head row),
    a subset of the indexes removed, and the anchor repair undone
    (guard trigger disabled only to stage, then re-enabled, so
    the re-run faces trigger-present + repair-incomplete).
    verified_* columns and every trigger stay installed."""
    from alembic import command
    from sqlalchemy import text

    command.upgrade(cfg, PREV_REVISION)
    _seed_anchor_needing_repair(eng)
    command.upgrade(cfg, "head")
    with eng.begin() as c:
        c.execute(text(
            "ALTER TABLE market_event_log_anchor "
            "DISABLE TRIGGER trg_market_event_anchor_guard"))
        c.execute(text(
            "UPDATE market_event_log_anchor SET anchored_id_max=100,"
            " anchor_fingerprint=:fp"),
            {"fp": _anchor_fingerprint(100)})
        c.execute(text(
            "ALTER TABLE market_event_log_anchor "
            "ENABLE TRIGGER trg_market_event_anchor_guard"))
        for name in drop_indexes:
            c.execute(text(f"DROP INDEX IF EXISTS {name}"))
        c.execute(text("DELETE FROM alembic_version"))
        c.execute(text(
            "INSERT INTO alembic_version (version_num) "
            "VALUES (:rev)"), {"rev": PREV_REVISION})


def _anchor_row(eng):
    from sqlalchemy import text

    with eng.connect() as c:
        return c.execute(text(
            "SELECT anchored_id_max, anchor_fingerprint "
            "FROM market_event_log_anchor")).one()


def _assert_guard_rejects_tamper(eng):
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    with eng.connect() as c:
        with pytest.raises(DBAPIError) as caught:
            c.execute(text(
                "UPDATE market_event_log_anchor "
                "SET anchored_id_max = anchored_id_max + 1"))
        assert sqlstate_of(caught.value) == "55000"
        c.rollback()


@pytestmark_pg
def test_autocommit_phase_timeouts_are_declared_values(
        pg_cfg, monkeypatch):
    """Blocker 1, values: an event trigger firing inside the
    autocommit CREATE INDEX CONCURRENTLY phase records the
    session's actual lock_timeout/statement_timeout; both must be
    the declared bounds, not provider defaults left by a SET
    LOCAL that died at the autocommit commit."""
    from alembic import command
    from sqlalchemy import text

    cfg, eng = pg_cfg
    monkeypatch.setenv("CG_MIGRATION_LOCK_TIMEOUT_SECONDS", "2")
    monkeypatch.setenv("CG_MIGRATION_STATEMENT_TIMEOUT_SECONDS", "19")
    command.upgrade(cfg, PREV_REVISION)
    with eng.begin() as c:
        c.execute(text(
            "CREATE TABLE cg_test_timeout_probe (tag text,"
            " lock_timeout text, statement_timeout text)"))
        c.execute(text(
            "CREATE FUNCTION cg_test_record_timeouts() "
            "RETURNS event_trigger AS $$ BEGIN "
            "INSERT INTO cg_test_timeout_probe VALUES (tg_tag,"
            " current_setting('lock_timeout'),"
            " current_setting('statement_timeout')); "
            "END $$ LANGUAGE plpgsql"))
        c.execute(text(
            "CREATE EVENT TRIGGER cg_test_timeout_probe_trg "
            "ON ddl_command_end "
            "WHEN TAG IN ('CREATE INDEX', 'DROP INDEX') "
            "EXECUTE FUNCTION cg_test_record_timeouts()"))
    command.upgrade(cfg, "head")
    with eng.connect() as c:
        rows = c.execute(text(
            "SELECT tag, lock_timeout, statement_timeout "
            "FROM cg_test_timeout_probe")).fetchall()
    creates = [r for r in rows if r[0] == "CREATE INDEX"]
    # All four concurrent index builds ran in the autocommit
    # phase under exactly the declared bounds.
    assert len(creates) == len(HEAD_INDEXES)
    assert all(r[1] == "2s" and r[2] == "19s" for r in creates), rows


def _head_upgrade_blocked_in_autocommit_phase(
        cfg, eng, monkeypatch, *, lock_s, statement_s, sleep_s):
    """Run the head upgrade while another session takes ACCESS
    EXCLUSIVE on the second index's table during the first
    concurrent index build (held open by a sleeping event
    trigger, so the window is deterministic).  Returns
    (exception, elapsed, holder_locked) with attempts=1 so the
    autocommit phase's own failure surfaces directly."""
    from alembic import command
    from sqlalchemy import text

    monkeypatch.setenv(
        "CG_MIGRATION_LOCK_TIMEOUT_SECONDS", str(lock_s))
    monkeypatch.setenv(
        "CG_MIGRATION_STATEMENT_TIMEOUT_SECONDS", str(statement_s))
    monkeypatch.setenv("CG_MIGRATION_LOCK_ATTEMPTS", "1")
    command.upgrade(cfg, PREV_REVISION)
    with eng.begin() as c:
        c.execute(text(
            "CREATE FUNCTION cg_test_sleep_on_index() "
            f"RETURNS event_trigger AS $$ BEGIN "
            f"PERFORM pg_sleep({sleep_s}); "
            "END $$ LANGUAGE plpgsql"))
        c.execute(text(
            "CREATE EVENT TRIGGER cg_test_sleep_trg "
            "ON ddl_command_end WHEN TAG IN ('CREATE INDEX') "
            "EXECUTE FUNCTION cg_test_sleep_on_index()"))

    locked = threading.Event()
    release = threading.Event()

    def hold_second_index_table():
        conn = eng.connect()
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                seen = conn.execute(text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE pid <> pg_backend_pid() AND query LIKE "
                    "'%CREATE INDEX CONCURRENTLY "
                    "ix_market_event_log_scope_batch_position%'"
                )).scalar()
                conn.rollback()
                if seen:
                    break
                time.sleep(0.01)
            else:
                return
            conn.execute(text(
                "LOCK TABLE evaluation_interval_deposits "
                "IN ACCESS EXCLUSIVE MODE"))
            locked.set()
            release.wait(timeout=60)
        finally:
            conn.close()

    holder = threading.Thread(
        target=hold_second_index_table, daemon=True)
    holder.start()
    started = time.monotonic()
    error = None
    try:
        command.upgrade(cfg, "head")
    except Exception as exc:  # asserted by the caller
        error = exc
    finally:
        elapsed = time.monotonic() - started
        release.set()
        holder.join(timeout=10)
    return error, elapsed, locked.is_set()


def _index_validity(eng):
    from sqlalchemy import bindparam, text

    with eng.connect() as c:
        return dict(c.execute(text(
            "SELECT indexrelid::regclass::text, indisvalid "
            "FROM pg_index WHERE indexrelid::regclass::text "
            "IN :names").bindparams(
                bindparam("names", expanding=True)),
            {"names": list(HEAD_INDEXES)}).fetchall())


@pytestmark_pg
def test_autocommit_phase_lock_timeout_is_55p03(pg_cfg, monkeypatch):
    """Blocker 1, lock behaviour: with lock_timeout (1s) below
    statement_timeout, a lock held against the second concurrent
    index build fails in the autocommit phase as 55P03 within the
    declared bound -- after the first index already committed,
    proving the failure is in that phase, not before it."""
    cfg, eng = pg_cfg
    error, elapsed, locked = _head_upgrade_blocked_in_autocommit_phase(
        cfg, eng, monkeypatch, lock_s=1, statement_s=30, sleep_s=2)
    assert locked, "holder never locked the second index table"
    assert error is not None, "head upgrade unexpectedly succeeded"
    assert sqlstate_of(error) == "55P03", error
    assert elapsed < 20
    validity = _index_validity(eng)
    assert validity.get(HEAD_INDEXES[0]) is True
    assert HEAD_INDEXES[1] not in validity


@pytestmark_pg
def test_autocommit_phase_statement_timeout_is_57014(
        pg_cfg, monkeypatch):
    """Blocker 1, statement behaviour: with statement_timeout (2s)
    below lock_timeout (10s), the same held lock in the
    autocommit phase fails as 57014 -- the declared statement
    bound is in force there, not a provider default."""
    cfg, eng = pg_cfg
    error, elapsed, locked = _head_upgrade_blocked_in_autocommit_phase(
        cfg, eng, monkeypatch, lock_s=10, statement_s=2, sleep_s=0.8)
    assert locked, "holder never locked the second index table"
    assert error is not None, "head upgrade unexpectedly succeeded"
    assert sqlstate_of(error) == "57014", error
    assert elapsed < 20
    validity = _index_validity(eng)
    assert validity.get(HEAD_INDEXES[0]) is True
    assert HEAD_INDEXES[1] not in validity


@pytestmark_pg
def test_anchor_repair_converges_with_guard_trigger_present(
        pg_cfg):
    """Blocker 2: guard trigger already installed + anchor repair
    incomplete (the state a crash after the trigger DDL commits
    leaves).  The re-run must drop the guard before repairing,
    apply the repair, and recreate the guard -- the old order
    raised 55000 from the guard on every re-run."""
    from alembic import command

    cfg, eng = pg_cfg
    _stage_partial_head_state(cfg, eng)
    assert _anchor_row(eng)[0] == 100
    command.upgrade(cfg, "head")
    anchored_id_max, fingerprint = _anchor_row(eng)
    assert anchored_id_max == 250
    assert fingerprint == _anchor_fingerprint(250)
    # Guard recreated after the repair and enforcing again.
    _assert_guard_rejects_tamper(eng)


@pytestmark_pg
def test_partial_production_state_completes_and_rerun_is_noop(
        pg_cfg):
    """Blocker 4: the exact partial production state -- verified_*
    columns present, anchor/triggers installed, only a subset of
    the indexes built, no head row in alembic_version, anchor
    repair incomplete.  One upgrade completes every remaining
    step without a dangerous redo and stamps the head revision;
    a second upgrade changes nothing."""
    from alembic import command
    from sqlalchemy import inspect, text

    cfg, eng = pg_cfg
    _stage_partial_head_state(
        cfg, eng, drop_indexes=HEAD_INDEXES[2:])
    # The staged state really is the partial one.
    columns = {c["name"] for c in
               inspect(eng).get_columns("path_progress_checkpoints")}
    assert {"verified_batch_seq", "verified_event_total",
            "verified_head_fingerprint",
            "verified_fingerprint"} <= columns
    assert set(_index_validity(eng)) == set(HEAD_INDEXES[:2])
    with eng.connect() as c:
        assert c.execute(text(
            "SELECT version_num FROM alembic_version")
        ).scalars().all() == [PREV_REVISION]

    command.upgrade(cfg, "head")

    def snapshot():
        with eng.connect() as c:
            version = c.execute(text(
                "SELECT version_num FROM alembic_version")
            ).scalars().all()
            triggers = sorted(c.execute(text(
                "SELECT tgname FROM pg_trigger "
                "WHERE NOT tgisinternal")).scalars().all())
        return (version, _anchor_row(eng), _index_validity(eng),
                triggers)

    version, anchor, validity, triggers = snapshot()
    assert version == [HEAD_REVISION]
    assert anchor[0] == 250
    assert anchor[1] == _anchor_fingerprint(250)
    assert validity == {name: True for name in HEAD_INDEXES}
    assert set(HEAD_TRIGGERS) <= set(triggers)
    _assert_guard_rejects_tamper(eng)

    before = snapshot()
    command.upgrade(cfg, "head")
    assert snapshot() == before
