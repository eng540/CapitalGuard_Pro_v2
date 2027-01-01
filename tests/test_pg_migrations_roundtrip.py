"""B1: real-PostgreSQL Alembic proofs (skipped unless CG_TEST_PG_URL points at a cg_test* database).

The fixture DROPs and recreates schema `public`. It only runs against a local (loopback/socket) server and a cg_test* database; use a disposable local cluster you created yourself.
Proves: upgrade base->head, full stepwise downgrade to base, re-upgrade, and that rows
survive a downgrade/upgrade of the newest revision.
"""
import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text

URL = os.environ.get("CG_TEST_PG_URL", "")
def _parse(url):
    """(database, host) from the SQLAlchemy URL; host is the TCP host or the ?host= unix-socket directory ('' if none)."""
    if not url:
        return "", ""
    from sqlalchemy.engine import make_url

    u = make_url(url)
    h = u.host or u.query.get("host") or ""
    return u.database or "", str(h)


def _is_local(host):
    return host == "" or host.startswith("/") or host in ("127.0.0.1", "localhost", "::1")
DBNAME, _HOST = _parse(URL)
_LOCAL = _is_local(_HOST)
pytestmark = pytest.mark.skipif(
    not (URL.startswith("postgresql") and DBNAME.startswith("cg_test") and _LOCAL),
    reason="set CG_TEST_PG_URL=postgresql+psycopg://.../cg_test_* to run PostgreSQL migration proofs",
)
ROOT = Path(__file__).resolve().parents[1]
CLUSTER_ID = os.environ.get("CG_TEST_PG_CLUSTER_ID", "")  # pg_control_system().system_identifier of YOUR disposable cluster


@pytest.fixture()
def cfg(monkeypatch):
    from alembic.config import Config

    monkeypatch.setenv("DATABASE_URL", URL.replace("psycopg2", "psycopg"))
    eng = create_engine(URL)
    with eng.connect() as c:
        actual = str(c.execute(text("select system_identifier from pg_control_system()")).scalar())
    if not CLUSTER_ID or actual != CLUSTER_ID:
        eng.dispose()
        pytest.skip("CG_TEST_PG_CLUSTER_ID must equal the system_identifier of the disposable cluster (refusing to drop schema)")
    with eng.begin() as c:
        c.execute(text("DROP SCHEMA public CASCADE"))
        c.execute(text("CREATE SCHEMA public"))
    c = Config(str(ROOT / "alembic.ini"))
    c.set_main_option("script_location", str(ROOT / "alembic"))
    yield c, eng
    eng.dispose()


def _tables(eng):
    return set(inspect(eng).get_table_names()) - {"alembic_version"}


def test_upgrade_head_downgrade_base_upgrade_head(cfg):
    from alembic import command
    from alembic.script import ScriptDirectory

    c, eng = cfg
    head = ScriptDirectory.from_config(c).get_current_head()
    command.upgrade(c, "head")
    with eng.connect() as conn:
        assert conn.execute(text("select version_num from alembic_version")).scalar() == head
    full = _tables(eng)
    assert "users" in full and "publication_deliveries" in full
    command.downgrade(c, "base")
    assert _tables(eng) == set()
    command.upgrade(c, "head")
    assert _tables(eng) == full


def test_stepwise_downgrade_never_fails(cfg):
    from alembic import command

    c, eng = cfg
    command.upgrade(c, "head")
    while True:
        with eng.connect() as conn:
            cur = conn.execute(text("select version_num from alembic_version")).scalar()
        if not cur:
            break
        command.downgrade(c, "-1")
        with eng.connect() as conn:
            if conn.execute(text("select count(*) from alembic_version")).scalar() == 0:
                break


def test_rows_survive_newest_revision_roundtrip(cfg):
    from alembic import command

    c, eng = cfg
    command.upgrade(c, "head")
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO users (telegram_user_id, user_type, is_active) VALUES (777001, 'TRADER', true)"))
    command.downgrade(c, "-1")
    command.upgrade(c, "head")
    with eng.connect() as conn:
        assert conn.execute(text("select count(*) from users where telegram_user_id=777001")).scalar() == 1


MID = "20251119_fix_enum_statuses"


def _snapshot(eng):
    q = {
        "users": "select id, telegram_user_id, user_type::text, is_active from users order by id",
        "channels": "select id, analyst_id, telegram_channel_id, is_active from channels order by id",
        "recs": "select id, analyst_id, channel_id, asset, side, entry::text, stop_loss::text, targets::text, status::text, is_shadow from recommendations order by id",
        "trades": "select id, user_id, asset, entry::text, targets::text, status::text, source_recommendation_id from user_trades order by id",
        "events": "select id, user_trade_id, event_type from user_trade_events order by id",
    }
    with eng.connect() as c:
        return {k: [tuple(r) for r in c.execute(text(v))] for k, v in q.items()}


def _seed(eng):
    with eng.begin() as c:
        c.execute(text("INSERT INTO users (id, telegram_user_id, user_type, is_active) VALUES (1, 9001, 'ANALYST', true), (2, 9002, 'TRADER', true), (3, 9003, 'TRADER', false)"))
        c.execute(text("INSERT INTO channels (id, analyst_id, telegram_channel_id, is_active) VALUES (1, 1, -1001, true)"))
        c.execute(text(
            "INSERT INTO recommendations (id, analyst_id, channel_id, asset, side, entry, stop_loss, targets, status, order_type, exit_strategy, is_shadow) VALUES "
            "(1,1,1,'BTCUSDT','LONG',100.50,95.25,'[{\"price\": 110.5, \"close_percent\": 50}]','ACTIVE','LIMIT','CLOSE_AT_FINAL_TP',false),"
            "(2,1,1,'ETHUSDT','SHORT',2000,2100,'[]','PENDING','MARKET','MANUAL_CLOSE_ONLY',true),"
            "(3,1,NULL,'SOLUSDT','LONG',20,18,'[]','CLOSED','MARKET','CLOSE_AT_FINAL_TP',false)"))
        c.execute(text(
            "INSERT INTO user_trades (id, user_id, asset, side, entry, stop_loss, targets, status, source_recommendation_id) VALUES "
            "(1,2,'BTCUSDT','LONG',100.5,95.25,'[]','ACTIVATED',1),(2,2,'ETHUSDT','SHORT',2000,2100,'[]','WATCHLIST',NULL),(3,3,'SOLUSDT','LONG',20,18,'[]','CLOSED',3)"))
        c.execute(text("INSERT INTO user_trade_events (id, user_trade_id, event_type) VALUES (1,1,'ACTIVATED'),(2,1,'NOTE'),(3,3,'CLOSED')"))
        for t in ("users", "channels", "recommendations", "user_trades", "user_trade_events"):
            c.execute(text(f"SELECT setval(pg_get_serial_sequence('{t}','id'), 100)"))


def test_rich_seeded_data_survives_upgrade_and_downgrade(cfg):
    from alembic import command

    c, eng = cfg
    command.upgrade(c, MID)
    _seed(eng)
    before = _snapshot(eng)
    assert len(before["recs"]) == 3 and len(before["trades"]) == 3 and len(before["events"]) == 3
    command.upgrade(c, "head")
    # Documented intentional repair (20251130_fix_stuck_shadow): shadow PENDING/ACTIVE recs are un-shadowed.
    expected = dict(before)
    expected["recs"] = [r[:-1] + (False,) if r[0] == 2 else r for r in before["recs"]]
    assert _snapshot(eng) == expected  # everything else preserved across ~35 revisions
    with eng.connect() as conn:
        orphans = conn.execute(text(
            "select count(*) from user_trades t left join recommendations r on r.id=t.source_recommendation_id "
            "where t.source_recommendation_id is not null and r.id is null")).scalar()
        assert orphans == 0
        assert conn.execute(text("select count(*) from pg_constraint where contype='f' and not convalidated")).scalar() == 0
    command.downgrade(c, MID)
    assert _snapshot(eng) == expected  # and back down (the shadow repair is intentionally not reversed)
    command.upgrade(c, "head")
    assert _snapshot(eng) == expected


def test_failed_upgrade_rolls_back_atomically_and_retry_succeeds(cfg):
    """Partial failure: a conflicting object makes a middle migration fail. Alembic's single
    transactional DDL run must leave no half-applied schema, and a retry after cleanup must work."""
    from alembic import command

    c, eng = cfg
    command.upgrade(c, MID)
    _seed(eng)
    before = _snapshot(eng)
    with eng.begin() as conn:
        conn.execute(text("CREATE VIEW dedup_ledger AS SELECT 1 AS x"))  # name used by 20251201 create_table
    with pytest.raises(Exception):
        command.upgrade(c, "head")
    with eng.connect() as conn:
        assert conn.execute(text("select version_num from alembic_version")).scalar() == MID
        assert conn.execute(text("select to_regclass('publication_deliveries')")).scalar() is None
    assert _snapshot(eng) == before
    with eng.begin() as conn:
        conn.execute(text("DROP VIEW dedup_ledger"))
    command.upgrade(c, "head")
    with eng.connect() as conn:
        assert conn.execute(text("select version_num from alembic_version")).scalar() != MID
    assert len(_snapshot(eng)["trades"]) == 3


def test_f06_upgrade_without_extension_privilege_and_with_it(cfg):
    """F-06: CREATE EXTENSION pg_trgm failing must not abort the migration transaction."""
    from alembic import command

    c, eng = cfg
    with eng.connect() as conn:
        if not conn.execute(text("select rolsuper from pg_roles where rolname=current_user")).scalar():
            pytest.skip("needs superuser to create the unprivileged role")
        conn.execute(text("commit"))
    with eng.begin() as conn:
        noext_pw = uuid.uuid4().hex  # dummy per-run password so the role can log in under scram/md5 as well as trust auth
        conn.execute(text("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='cg_test_noext') THEN CREATE ROLE cg_test_noext LOGIN; END IF; END $$"))
        conn.execute(text(f"ALTER ROLE cg_test_noext LOGIN PASSWORD '{noext_pw}'"))
        conn.execute(text("GRANT ALL ON SCHEMA public TO cg_test_noext"))
        conn.execute(text("REVOKE CREATE ON DATABASE %s FROM PUBLIC, cg_test_noext" % DBNAME))
        conn.execute(text("DROP EXTENSION IF EXISTS pg_trgm"))
    from sqlalchemy.engine import make_url

    os.environ["DATABASE_URL"] = make_url(URL.replace("psycopg2", "psycopg")).set(username="cg_test_noext", password=noext_pw).render_as_string(hide_password=False).replace("%2F", "/")
    command.upgrade(c, "head")
    with eng.connect() as conn:
        assert conn.execute(text("select count(*) from pg_extension where extname='pg_trgm'")).scalar() == 0
        assert conn.execute(text("select to_regclass('idx_attempts_used_template')")).scalar() is not None  # later steps still ran
        assert conn.execute(text("select to_regclass('idx_templates_pattern_gin')")).scalar() is None
    command.downgrade(c, "base")
    with eng.begin() as conn:
        conn.execute(text("GRANT CREATE ON DATABASE %s TO PUBLIC" % DBNAME))
    os.environ["DATABASE_URL"] = URL.replace("psycopg2", "psycopg")
    with eng.connect() as conn:
        has_trgm = conn.execute(text("select count(*) from pg_available_extensions where name='pg_trgm'")).scalar() == 1
    if not has_trgm:
        pytest.skip("ENVIRONMENT PRECONDITION: this server build has no contrib pg_trgm; the 'with extension' half of F-06 was not run (the no-extension half above passed)")
    command.upgrade(c, "head")
    with eng.connect() as conn:
        assert conn.execute(text("select to_regclass('idx_templates_pattern_gin')")).scalar() is not None


@pytest.mark.xfail(strict=True, reason="OWNER/SEMANTIC DECISION PENDING: legacy user_trades.status 'OPEN' is force-closed by 20251119_fix_enum_statuses; mapping to ACTIVATED may be the faithful one")
def test_legacy_open_user_trade_is_not_silently_closed(cfg):
    from alembic import command

    c, eng = cfg
    command.upgrade(c, "20251110_add_user_trade_events_safe")
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO users (id, telegram_user_id, user_type, is_active) VALUES (1, 1, 'TRADER', true)"))
        conn.execute(text("INSERT INTO user_trades (user_id, asset, side, entry, stop_loss, targets, status) VALUES (1,'BTCUSDT','LONG',1,1,'[]','OPEN')"))
    command.upgrade(c, "head")
    with eng.connect() as conn:
        assert conn.execute(text("select status::text from user_trades")).scalar() != "CLOSED"



def test_migrated_schema_event_log_append_only(cfg):
    """Trigger behavior on the Alembic-migrated schema itself,
    not only create_all/after_create."""
    from alembic import command
    c, eng = cfg
    command.upgrade(c, "head")
    with eng.begin() as conn:
        conn.execute(text(
            "INSERT INTO market_event_log (venue, market, symbol, "
            "agg_id, price, qty, event_time_ms, receive_time_ms, "
            "sources, sequence_state, window_n, fingerprint, "
            "batch_seq, position) VALUES ('binance','Futures',"
            "'BTCUSDT',1,'100','1',1000,1000,'live','point',1,"
            ":fp,1,0)"), {"fp": "a" * 64})
    with eng.connect() as conn:
        try:
            conn.execute(text(
                "UPDATE market_event_log SET price='999' "
                "WHERE agg_id=1"))
            conn.commit()
            raise AssertionError("payload update must be blocked")
        except Exception as exc:
            assert "market_event_log_payload_immutable" in str(exc)
            conn.rollback()


def test_migrated_schema_head_anchor_triggers_roundtrip(cfg):
    from alembic import command
    c, eng = cfg
    command.upgrade(c, "head")
    with eng.begin() as conn:
        conn.execute(text(
            "INSERT INTO market_event_batch_head (venue, market,"
            " symbol, batch_seq, id_min, id_max, event_count,"
            " fingerprint, prev_fingerprint, created_at) VALUES "
            "('binance','Futures','BTCUSDT',1,1,1,1,:fp,'',now())"),
            {"fp": "a" * 64})
        conn.execute(text(
            "INSERT INTO market_event_log_anchor (venue, market,"
            " symbol, anchored_batch_seq, anchored_head_fingerprint,"
            " anchored_id_max, anchored_event_total,"
            " anchor_fingerprint, prev_anchor_fingerprint, updated_at)"
            " VALUES ('binance','Futures','BTCUSDT',1,:fp,1,1,"
            ":afp,'',now())"),
            {"fp": "a" * 64, "afp": "b" * 64})
    with eng.connect() as conn:
        for stmt, marker in (
                ("UPDATE market_event_batch_head SET event_count=9",
                 "market_event_batch_head_append_only"),
                ("DELETE FROM market_event_log_anchor",
                 "market_event_log_anchor_append_only"),
                ("UPDATE market_event_log_anchor "
                 "SET prev_anchor_fingerprint='x'",
                 "market_event_log_anchor_not_monotonic")):
            with pytest.raises(Exception) as caught:
                conn.execute(text(stmt))
                conn.commit()
            assert marker in str(caught.value), stmt
            conn.rollback()
    # Insert guard on the migrated schema: sealed batch rejects,
    # same-transaction head+event lands.
    with eng.connect() as conn:
        with pytest.raises(Exception) as caught:
            conn.execute(text(
                "INSERT INTO market_event_log (venue, market, symbol,"
                " agg_id, price, qty, event_time_ms, receive_time_ms,"
                " sources, sequence_state, window_n, fingerprint,"
                " batch_seq, position) VALUES ('binance','Futures',"
                "'BTCUSDT',9,'1','1',1,1,'live','point',1,:fp,1,9)"),
                {"fp": "d" * 64})
            conn.commit()
        assert "insert_into_sealed_batch" in str(caught.value)
        conn.rollback()
    with eng.begin() as conn:
        conn.execute(text(
            "INSERT INTO market_event_batch_head (venue, market,"
            " symbol, batch_seq, id_min, id_max, event_count,"
            " fingerprint, prev_fingerprint, created_at) VALUES "
            "('binance','Futures','BTCUSDT',2,2,2,1,:fp,:pfp,now())"),
            {"fp": "e" * 64, "pfp": "a" * 64})
        conn.execute(text(
            "INSERT INTO market_event_log (venue, market, symbol,"
            " agg_id, price, qty, event_time_ms, receive_time_ms,"
            " sources, sequence_state, window_n, fingerprint,"
            " batch_seq, position) VALUES ('binance','Futures',"
            "'BTCUSDT',2,'1','1',1,1,'live','point',1,:fp,2,0)"),
            {"fp": "f" * 64})
    command.downgrade(c, "-1")
    command.upgrade(c, "head")
    with eng.connect() as conn:
        names = {row[0] for row in conn.execute(text(
            "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal"))}
    assert "trg_market_event_head_immutable" in names
    assert "trg_market_event_anchor_guard" in names
    assert "trg_market_event_log_insert_guard" in names


def test_migration_repairs_deficient_anchor_id_max(cfg):
    from alembic import command
    c, eng = cfg
    command.upgrade(c, "20261231_progress_checkpoints")
    with eng.begin() as conn:
        for seq, id_max in ((1, 3), (2, 5), (3, 4)):
            conn.execute(text(
                "INSERT INTO market_event_batch_head (venue, market,"
                " symbol, batch_seq, id_min, id_max, event_count,"
                " fingerprint, prev_fingerprint, created_at) VALUES "
                "('binance','Futures','BTCUSDT',:seq,:id,:id,1,"
                ":fp,'',now())"),
                {"seq": seq, "id": id_max, "fp": str(seq) * 64})
        conn.execute(text(
            "INSERT INTO market_event_log_anchor (venue, market,"
            " symbol, anchored_batch_seq, anchored_head_fingerprint,"
            " anchored_id_max, anchored_event_total,"
            " anchor_fingerprint, prev_anchor_fingerprint, updated_at)"
            " VALUES ('binance','Futures','BTCUSDT',3,:fp,4,3,"
            ":afp,'',now())"),
            {"fp": "3" * 64, "afp": "0" * 64})
    command.upgrade(c, "head")
    import hashlib
    expected_fp = hashlib.sha256("|".join([
        "event_log_anchor", "binance", "Futures", "BTCUSDT", "3",
        "3" * 64, "5", "3", ""]).encode()).hexdigest()
    with eng.connect() as conn:
        row = conn.execute(text(
            "SELECT anchored_id_max, anchor_fingerprint "
            "FROM market_event_log_anchor")).one()
    assert row[0] == 5
    assert row[1] == expected_fp
    command.downgrade(c, "-1")
    command.upgrade(c, "head")
    with eng.connect() as conn:
        row = conn.execute(text(
            "SELECT anchored_id_max, anchor_fingerprint "
            "FROM market_event_log_anchor")).one()
    assert (row[0], row[1]) == (5, expected_fp)
