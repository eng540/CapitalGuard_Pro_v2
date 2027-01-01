"""Migration lock hardening (deploy #0ac2c7dc crash loop).

Unit: bounded retry classification/backoff/named exhaustion.
Real PostgreSQL (skipped unless CG_TEST_PG_URL is a local cg_test*
database on the cluster named by CG_TEST_PG_CLUSTER_ID, same guard
as test_pg_migrations_roundtrip): a held lock that releases lets
the head migration succeed through retries; a permanent lock
fails named within the bounded budget, never an endless loop.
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
