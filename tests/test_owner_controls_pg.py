"""PostgreSQL proofs for owner controls (skipped unless CG_TEST_PG_URL
points at a disposable local cg_test* cluster, same guard as the
migration roundtrip suite): archive lifecycle across
downgrade/re-upgrade with schema parity, downgrade refusal under a
live pause, and concurrent first saves upserting atomically.
"""
import importlib.util
import os
import threading
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services import owner_controls as oc

URL = os.environ.get("CG_TEST_PG_URL", "")


def _parse(url):
    if not url:
        return "", ""
    from sqlalchemy.engine import make_url

    u = make_url(url)
    return u.database or "", str(u.host or u.query.get("host") or "")


DBNAME, _HOST = _parse(URL)
_LOCAL = _HOST == "" or _HOST.startswith("/") or _HOST in ("127.0.0.1", "localhost", "::1")
pytestmark = pytest.mark.skipif(
    not (URL.startswith("postgresql") and DBNAME.startswith("cg_test") and _LOCAL),
    reason="set CG_TEST_PG_URL=postgresql+psycopg://.../cg_test_* for PostgreSQL owner-control proofs",
)
CLUSTER_ID = os.environ.get("CG_TEST_PG_CLUSTER_ID", "")
MIGRATION = Path(__file__).resolve().parents[1] / "alembic/versions/20261220_owner_surface_controls.py"


@pytest.fixture()
def engine():
    eng = sa.create_engine(URL)
    with eng.connect() as conn:
        actual = str(conn.execute(
            sa.text("select system_identifier from pg_control_system()")).scalar())
    if not CLUSTER_ID or actual != CLUSTER_ID:
        eng.dispose()
        pytest.skip("CG_TEST_PG_CLUSTER_ID must equal the disposable cluster id")
    with eng.begin() as conn:
        conn.execute(sa.text("DROP TABLE IF EXISTS owner_surface_controls_archive"))
        conn.execute(sa.text("DROP TABLE IF EXISTS owner_surface_controls"))
    yield eng
    with eng.begin() as conn:
        conn.execute(sa.text("DROP TABLE IF EXISTS owner_surface_controls_archive"))
        conn.execute(sa.text("DROP TABLE IF EXISTS owner_surface_controls"))
    eng.dispose()


def _migration():
    spec = importlib.util.spec_from_file_location("owner_controls_migration_pg", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(engine, fn):
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            fn()


def _tables(engine):
    return set(sa.inspect(engine).get_table_names())


def test_pg_archive_lifecycle_and_downgrade_refusal(engine):
    migration = _migration()
    _run(engine, migration.upgrade)
    assert "owner_surface_controls_archive" not in _tables(engine)
    with engine.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO owner_surface_controls (surface_key, state, reason)"
            " VALUES ('channel_audit', 'paused', 'إيقاف عام')"))
    with pytest.raises(RuntimeError, match="downgrade refused"):
        _run(engine, migration.downgrade)
    assert "owner_surface_controls" in _tables(engine)
    assert "owner_surface_controls_archive" not in _tables(engine)
    with engine.begin() as conn:
        conn.execute(sa.text(
            "UPDATE owner_surface_controls SET state='open', reason=''"))
    _run(engine, migration.downgrade)
    assert "owner_surface_controls" not in _tables(engine)
    assert "owner_surface_controls_archive" in _tables(engine)
    _run(engine, migration.upgrade)
    # Restored and archive dropped: parity with a fresh upgrade.
    assert "owner_surface_controls" in _tables(engine)
    assert "owner_surface_controls_archive" not in _tables(engine)
    with engine.connect() as conn:
        assert conn.execute(sa.text(
            "SELECT state FROM owner_surface_controls"
            " WHERE surface_key='channel_audit'")).scalar() == "open"
    # No rows -> downgrade leaves nothing behind (base stays clean).
    with engine.begin() as conn:
        conn.execute(sa.text("DELETE FROM owner_surface_controls"))
    _run(engine, migration.downgrade)
    assert "owner_surface_controls" not in _tables(engine)
    assert "owner_surface_controls_archive" not in _tables(engine)


def test_pg_concurrent_first_saves_upsert(engine):
    migration = _migration()
    _run(engine, migration.upgrade)
    factory = sessionmaker(bind=engine)
    barrier = threading.Barrier(2)
    errors = []

    def save(state, reason):
        session = factory()
        try:
            barrier.wait(timeout=10)
            oc.set_control(session, "channel_audit", state, reason, 1)
            session.commit()
        except Exception as exc:
            errors.append(exc)
            session.rollback()
        finally:
            session.close()

    threads = [
        threading.Thread(target=save, args=(oc.RESTRICTED, "قيد أول")),
        threading.Thread(target=save, args=(oc.PAUSED, "إيقاف أول")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors, errors
    with engine.connect() as conn:
        rows = conn.execute(sa.text(
            "SELECT state, reason FROM owner_surface_controls")).fetchall()
    assert len(rows) == 1
    assert tuple(rows[0]) in {(oc.RESTRICTED, "قيد أول"), (oc.PAUSED, "إيقاف أول")}
