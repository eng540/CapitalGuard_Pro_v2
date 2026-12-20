"""Owner-controls migration: archive lifecycle and rollback refusal.

Runs the real Alembic migration functions against SQLite (portable
SQL; the PostgreSQL proof is the CG_TEST_PG_URL suite) and decides
gates through the real owner_controls service with fresh sessions
standing for new workers. Contract: downgrade under a live
restriction is refused declared and changes nothing (a pre-controls
binary must never serve a restricted surface as open); downgrade
with only open rows archives them; re-upgrade restores and DROPS the
archive, so head schema parity matches a fresh database and a full
downgrade to base leaves no table behind.
"""
import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services import owner_controls as oc

MIGRATION = Path(__file__).resolve().parents[1] / "alembic/versions/20261220_owner_surface_controls.py"


def _migration():
    spec = importlib.util.spec_from_file_location("owner_controls_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(engine, fn):
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            fn()


def _count(engine, table):
    with engine.connect() as conn:
        if not sa.inspect(conn).has_table(table):
            return None
        return conn.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar()


def _worker(engine):
    # A fresh session = a newly started worker with no process memory.
    return sessionmaker(bind=engine)()


def test_downgrade_refused_under_live_restriction_changes_nothing():
    # Reviewer scenario: global pause saved, then DB downgrade + old
    # binary served an authenticated analyst 200. The downgrade itself
    # must now refuse declared, leaving schema and pause untouched, so
    # the incompatible pair can never be constructed silently.
    engine, migration = sa.create_engine("sqlite://"), _migration()
    _run(engine, migration.upgrade)
    with engine.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO owner_surface_controls (surface_key, state, reason)"
            " VALUES ('channel_audit', 'paused', 'إيقاف عام بقرار المالك'),"
            " ('web_personal_reads', 'restricted', 'صيانة')"))
    with pytest.raises(RuntimeError, match="downgrade refused"):
        _run(engine, migration.downgrade)
    # Nothing changed: main table and both restrictions intact, no
    # archive created, and a fresh worker still refuses everyone.
    assert _count(engine, "owner_surface_controls") == 2
    assert _count(engine, "owner_surface_controls_archive") is None
    worker = _worker(engine)
    assert oc.globally_paused("channel_audit", worker) is True
    for role in ("trader", "analyst", "admin"):
        assert oc.role_allowed("channel_audit", role, worker) is False
    worker.close()
    # Owner opens every surface (recorded decision): downgrade then
    # proceeds, archives the open rows, and re-upgrade restores them
    # and drops the archive table entirely.
    with engine.begin() as conn:
        conn.execute(sa.text(
            "UPDATE owner_surface_controls SET state='open', reason=''"))
    _run(engine, migration.downgrade)
    assert _count(engine, "owner_surface_controls") is None
    assert _count(engine, "owner_surface_controls_archive") == 2
    _run(engine, migration.downgrade)  # repeated: archive untouched
    assert _count(engine, "owner_surface_controls_archive") == 2
    _run(engine, migration.upgrade)
    assert _count(engine, "owner_surface_controls") == 2
    assert _count(engine, "owner_surface_controls_archive") is None  # dropped
    _run(engine, migration.upgrade)  # repeated: no duplication
    assert _count(engine, "owner_surface_controls") == 2
    assert _count(engine, "owner_surface_controls_archive") is None


def test_downgrade_with_no_rows_leaves_no_archive_behind():
    # Full downgrade to base must leave no table: with nothing to
    # preserve, no archive is created at all.
    engine, migration = sa.create_engine("sqlite://"), _migration()
    _run(engine, migration.upgrade)
    assert _count(engine, "owner_surface_controls_archive") is None
    _run(engine, migration.downgrade)
    assert _count(engine, "owner_surface_controls") is None
    assert _count(engine, "owner_surface_controls_archive") is None
    _run(engine, migration.upgrade)  # clean re-upgrade, parity with fresh
    assert _count(engine, "owner_surface_controls") == 0
    assert _count(engine, "owner_surface_controls_archive") is None


def test_legacy_archive_restored_and_dropped_on_upgrade():
    # A legacy archive (older downgrade) holding a restriction, behind
    # a pre-existing empty main table from an interrupted upgrade:
    # upgrade restores the restriction and drops the archive, never
    # leaving it empty behind a schema-parity check.
    engine, migration = sa.create_engine("sqlite://"), _migration()
    _run(engine, migration.upgrade)
    with engine.begin() as conn:
        conn.execute(sa.text(
            "CREATE TABLE owner_surface_controls_archive ("
            " surface_key VARCHAR(64) PRIMARY KEY,"
            " state VARCHAR(16) NOT NULL,"
            " reason VARCHAR(500) NOT NULL DEFAULT '',"
            " updated_by_telegram_id BIGINT, updated_at DATETIME,"
            " archived_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)"))
        conn.execute(sa.text(
            "INSERT INTO owner_surface_controls_archive"
            " (surface_key, state, reason)"
            " VALUES ('channel_audit', 'restricted', 'قيد مؤرشف')"))
    _run(engine, migration.upgrade)
    assert _count(engine, "owner_surface_controls") == 1
    assert _count(engine, "owner_surface_controls_archive") is None
    worker = _worker(engine)
    assert oc.role_allowed("channel_audit", "trader", worker) is False
    assert oc.role_allowed("channel_audit", "analyst", worker) is True
    worker.close()


def test_incompatible_schema_refuses_declared_not_open():
    # New version on a pre-migration / rolled-back schema: gates refuse
    # with the declared Arabic incompatibility, never a guessed open.
    engine, migration = sa.create_engine("sqlite://"), _migration()
    worker = _worker(engine)
    with pytest.raises(oc.OwnerControlSchemaIncompatible) as refused:
        oc.role_allowed("channel_audit", "trader", worker)
    assert "غير متوافق" in refused.value.message
    worker.close()
    _run(engine, migration.upgrade)
    worker = _worker(engine)
    assert oc.role_allowed("channel_audit", "trader", worker) is True
    worker.close()
    _run(engine, migration.downgrade)  # no rows: clean, no archive
    worker = _worker(engine)
    with pytest.raises(oc.OwnerControlSchemaIncompatible):
        oc.role_allowed("channel_audit", "analyst", worker)
    worker.close()


def test_failed_save_leaves_no_restriction():
    engine, migration = sa.create_engine("sqlite://"), _migration()
    _run(engine, migration.upgrade)
    with pytest.raises(Exception):
        with engine.begin() as conn:
            conn.execute(sa.text(
                "INSERT INTO owner_surface_controls (surface_key, state, reason)"
                " VALUES ('historical_intake', 'restricted', 'x')"))
            conn.execute(sa.text("SELECT * FROM table_that_does_not_exist"))
    assert _count(engine, "owner_surface_controls") == 0


def test_migration_chains_after_backup_schedule_single_head():
    # Two heads would make `alembic upgrade head` ambiguous: this
    # migration must chain after backup_schedule on the main line.
    migration = _migration()
    assert migration.down_revision == "20261220_backup_schedule"
    versions = Path(__file__).resolve().parents[1] / "alembic/versions"
    downs = {}
    for f in versions.glob("*.py"):
        for line in f.read_text().splitlines():
            if line.startswith("down_revision"):
                downs.setdefault(
                    line.split("=", 1)[1].strip().strip("'\" "), []).append(f.name)
    assert downs.get("20261220_backup_schedule") == [
        "20261220_owner_surface_controls.py"]
