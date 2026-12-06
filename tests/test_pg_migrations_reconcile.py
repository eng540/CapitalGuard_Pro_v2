"""B1 patch 2: tests for 20260910_reconcile_model_drift (real PostgreSQL; same guards/fixture as test_pg_migrations_roundtrip)."""
import pytest
from sqlalchemy import inspect, text

from tests.test_pg_migrations_roundtrip import cfg, pytestmark  # noqa: F401

# These tests prove the reconcile migration's downgrade. "-1" from head stopped meaning that once newer
# migrations were added, so revert explicitly to the revision just before it (newer additive steps revert too).
REVERT_TO = "20260909_add_replay_lineage"


def test_reconcile_migration_backfills_enforces_and_reverses(cfg):
    from alembic import command

    c, eng = cfg
    command.upgrade(c, "20260909_add_replay_lineage")
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO users (id, telegram_user_id, user_type, is_active) VALUES (1, 1, 'TRADER', true)"))
        conn.execute(text("INSERT INTO watched_channels (user_id, telegram_channel_id, channel_catalog_id) VALUES (1, -5, 424242)"))
        conn.execute(text("UPDATE watched_channels SET created_at = NULL, updated_at = NULL"))
        conn.execute(text("INSERT INTO channels (analyst_id, telegram_channel_id, is_active, channel_catalog_id) VALUES (1, -6, true, 424242)"))
    command.upgrade(c, "head")
    insp = inspect(eng)
    with eng.connect() as conn:
        row = conn.execute(text("select created_at, updated_at, channel_catalog_id from watched_channels")).one()
        assert row.created_at is not None and row.updated_at is not None
        assert row.channel_catalog_id is None  # orphan reference cleared
        assert conn.execute(text("select channel_catalog_id from channels")).scalar() is None
        audit = conn.execute(text("select source_table, old_channel_catalog_id from migration_audit_orphan_channel_refs order by source_table")).all()
        assert [tuple(a) for a in audit] == [("channels", 424242), ("watched_channels", 424242)]  # auditable, exact counts
    cols = {c_["name"]: c_ for c_ in insp.get_columns("watched_channels")}
    assert cols["created_at"]["nullable"] is False and cols["updated_at"]["nullable"] is False
    for t in ("channels", "watched_channels"):
        assert any(fk["constrained_columns"] == ["channel_catalog_id"] and fk["referred_table"] == "channel_catalog" for fk in insp.get_foreign_keys(t))
    command.downgrade(c, REVERT_TO)
    insp = inspect(eng)
    assert not any(fk["constrained_columns"] == ["channel_catalog_id"] for fk in insp.get_foreign_keys("watched_channels"))
    with eng.connect() as conn:
        assert conn.execute(text("select count(*) from watched_channels")).scalar() == 1
        # downgrade restores the cleared orphan references exactly and removes the audit table
        assert conn.execute(text("select channel_catalog_id from watched_channels")).scalar() == 424242
        assert conn.execute(text("select channel_catalog_id from channels")).scalar() == 424242
        assert conn.execute(text("select to_regclass('migration_audit_orphan_channel_refs')")).scalar() is None
    command.upgrade(c, "head")  # re-upgrade is repeatable


def test_no_substantive_model_drift_at_head(cfg):
    """Models and migrations agree on tables, columns, nullability and foreign keys (index naming and JSON repr noise ignored)."""
    from alembic import command
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    import capitalguard.infrastructure.db.models  # noqa: F401
    from capitalguard.infrastructure.db.models.base import Base

    c, eng = cfg
    command.upgrade(c, "head")
    with eng.connect() as conn:
        diffs = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    flat = []
    for d in diffs:
        flat.extend(d if isinstance(d, list) else [d])
    substantive = [d for d in flat if d[0] in ("add_table", "remove_table", "add_column", "remove_column", "add_fk", "remove_fk", "modify_nullable")]
    assert not [d for d in substantive if d[0] not in ("remove_table",)], substantive


def test_backfill_is_logged_synthetic_and_restored_to_null_on_downgrade(cfg):
    from alembic import command

    c, eng = cfg
    command.upgrade(c, "20260909_add_replay_lineage")
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO users (id, telegram_user_id, user_type, is_active) VALUES (1, 1, 'TRADER', true)"))
        conn.execute(text("INSERT INTO watched_channels (user_id, telegram_channel_id) VALUES (1, -5), (1, -6)"))
        conn.execute(text("UPDATE watched_channels SET created_at = NULL, updated_at = NULL WHERE telegram_channel_id = -5"))
    command.upgrade(c, "head")
    with eng.connect() as conn:
        log = conn.execute(text("select object_name, note from migration_audit_reconcile_log where kind='TS_BACKFILL' order by object_name")).all()
        assert [tuple(r) for r in log] == [("watched_channels.created_at", "synthetic now() placeholder"), ("watched_channels.updated_at", "synthetic now() placeholder")]
    command.downgrade(c, REVERT_TO)
    with eng.connect() as conn:
        rows = conn.execute(text("select telegram_channel_id, created_at is null, updated_at is null from watched_channels order by telegram_channel_id")).all()
        assert [tuple(r) for r in rows] == [(-6, False, False), (-5, True, True)]  # only the backfilled row returns to NULL
        assert conn.execute(text("select to_regclass('migration_audit_reconcile_log')")).scalar() is None


def test_preexisting_same_named_index_survives_upgrade_and_downgrade(cfg):
    from alembic import command

    c, eng = cfg
    command.upgrade(c, "20260909_add_replay_lineage")
    with eng.begin() as conn:
        conn.execute(text('CREATE INDEX ix_recommendations_is_shadow ON recommendations (is_shadow)'))  # pre-existing, owned by someone else
    command.upgrade(c, "head")
    with eng.connect() as conn:
        mine = conn.execute(text("select count(*) from migration_audit_reconcile_log where kind='INDEX_CREATED' and object_name='ix_recommendations_is_shadow'")).scalar()
        assert mine == 0  # not recorded as created by this revision
        assert conn.execute(text("select count(*) from migration_audit_reconcile_log where kind='INDEX_CREATED'")).scalar() == 33
    command.downgrade(c, REVERT_TO)
    with eng.connect() as conn:
        assert conn.execute(text("select to_regclass('ix_recommendations_is_shadow')")).scalar() is not None  # survived
        assert conn.execute(text("select to_regclass('ix_historical_message_revisions_message_id')")).scalar() is None  # ours removed


def test_downgrade_does_not_clobber_real_post_upgrade_timestamp_updates(cfg):
    from alembic import command

    c, eng = cfg
    command.upgrade(c, "20260909_add_replay_lineage")
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO users (id, telegram_user_id, user_type, is_active) VALUES (1, 1, 'TRADER', true)"))
        conn.execute(text("INSERT INTO watched_channels (user_id, telegram_channel_id) VALUES (1, -5), (1, -6)"))
        conn.execute(text("UPDATE watched_channels SET created_at = NULL, updated_at = NULL"))
    command.upgrade(c, "head")
    with eng.begin() as conn:  # real application writes after the upgrade, to ONE row only
        conn.execute(text("UPDATE watched_channels SET created_at = '2026-01-02T03:04:05Z', updated_at = '2026-01-03T00:00:00Z' WHERE telegram_channel_id = -5"))
    command.downgrade(c, REVERT_TO)
    with eng.connect() as conn:
        rows = {r[0]: tuple(r[1:]) for r in conn.execute(text("select telegram_channel_id, created_at is null, updated_at is null, created_at = timestamptz '2026-01-02T03:04:05Z' from watched_channels"))}
        assert rows[-5][0] is False and rows[-5][1] is False and rows[-5][2] is True  # real values preserved
        assert rows[-6][0] is True and rows[-6][1] is True  # untouched synthetic values reverted to NULL
        kept = conn.execute(text("select object_name, row_id from migration_audit_reconcile_log order by object_name")).all()
        assert len(kept) == 2  # evidence for the two unrestored cells is retained, table not dropped


def test_unrestored_orphan_audit_rows_are_retained(cfg):
    from alembic import command

    c, eng = cfg
    command.upgrade(c, "20260909_add_replay_lineage")
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO users (id, telegram_user_id, user_type, is_active) VALUES (1, 1, 'TRADER', true)"))
        conn.execute(text("INSERT INTO channels (id, analyst_id, telegram_channel_id, is_active, channel_catalog_id) VALUES (1, 1, -6, true, 424242)"))
    command.upgrade(c, "head")
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO channel_catalog (id, public_ref, channel_code, telegram_channel_id, is_active) VALUES (7, 'CH-X', 'CH-000007', -6, true)"))
        conn.execute(text("UPDATE channels SET channel_catalog_id = 7"))  # real post-upgrade link
    command.downgrade(c, REVERT_TO)
    with eng.connect() as conn:
        assert conn.execute(text("select channel_catalog_id from channels")).scalar() == 7  # not overwritten
        assert conn.execute(text("select old_channel_catalog_id from migration_audit_orphan_channel_refs")).scalar() == 424242  # evidence kept
