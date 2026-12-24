"""Reviewer blockers on c27495d3 (Redis-outage PostgreSQL persistence):

1. Sticky backend: state saved in PostgreSQL while Redis is absent
   must survive a later startup after Redis answers again -- a
   successful ping alone never reselects the stale Redis store.
2. Rollback: the previous release refuses the migrated schema, and
   downgrading must archive (not drop) Telegram state; re-upgrade
   restores it, and the rollback decision names that path.
3. Price subscription: a required symbol handoff awaits the actual
   subscription result without Redis, and surfaces failure when the
   subscription raises, is not executed, or does not finish.
"""
import asyncio
import importlib.util
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import sqlalchemy as sa
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.infrastructure.telegram_persistence import (
    PostgresPersistence,
    build_startup_persistence,
)


@pytest.fixture()
def pg(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/persistence.db")
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    return factory, engine


class _FakeRedis:
    """A Redis that answers ping again, holding stale old state."""

    def __init__(self):
        self.hashes = {"ptb:v2:user_data": {b"42": b"stale"}}
        self.values = {}

    def ping(self):
        return True

    def hgetall(self, key):
        return self.hashes.get(key, {})

    def get(self, key):
        return self.values.get(key)


def _redis_back(monkeypatch):
    import redis
    fake = _FakeRedis()
    monkeypatch.setattr(redis, "from_url", lambda *a, **k: fake)
    return fake


# --- Blocker 1: sticky backend -------------------------------------------

@pytest.mark.asyncio
async def test_state_saved_in_postgres_survives_redis_return(pg, monkeypatch):
    factory, engine = pg
    # Redis absent: PostgreSQL selected, new state saved there.
    first, backend = build_startup_persistence(
        redis_url="redis://127.0.0.1:6399/0",
        session_factory=factory, engine=engine)
    assert backend == "postgresql"
    await first.update_user_data(42, {"state": "new-in-postgres"})

    # Redis answers again at the next startup: ping alone must not
    # switch the store or resurrect the stale Redis entry.
    _redis_back(monkeypatch)
    second, backend = build_startup_persistence(
        redis_url="redis://redis-back/0",
        session_factory=factory, engine=engine)
    assert backend == "postgresql"
    assert isinstance(second, PostgresPersistence)
    assert await second.get_user_data() == {42: {"state": "new-in-postgres"}}


@pytest.mark.asyncio
async def test_pre_marker_postgres_state_is_also_sticky(pg, monkeypatch):
    # State saved by the first PostgreSQL build (c27495d3), before the
    # selection marker existed: any entry in the table is transition
    # evidence and must not vanish behind a returning Redis.
    factory, engine = pg
    legacy = PostgresPersistence(session_factory=factory, engine=engine)
    await legacy.update_bot_data({"mode": "saved-before-marker"})

    _redis_back(monkeypatch)
    persistence, backend = build_startup_persistence(
        redis_url="redis://redis-back/0",
        session_factory=factory, engine=engine)
    assert backend == "postgresql"
    assert await persistence.get_bot_data() == {"mode": "saved-before-marker"}


@pytest.mark.asyncio
async def test_sticky_even_after_all_state_deleted(pg, monkeypatch):
    factory, engine = pg
    first, _ = build_startup_persistence(
        redis_url="", session_factory=factory, engine=engine)
    await first.update_user_data(42, {"state": "x"})
    await first.drop_user_data(42)
    assert await first.get_user_data() == {}

    _redis_back(monkeypatch)
    second, backend = build_startup_persistence(
        redis_url="redis://redis-back/0",
        session_factory=factory, engine=engine)
    assert backend == "postgresql"  # marker holds; stale Redis not revived
    assert await second.get_user_data() == {}


def test_redis_still_used_before_any_transition(pg, monkeypatch):
    # No working function ended: with no PostgreSQL transition
    # recorded and Redis answering, Redis remains the backend.
    factory, engine = pg
    _redis_back(monkeypatch)
    persistence, backend = build_startup_persistence(
        redis_url="redis://redis-up/0",
        session_factory=factory, engine=engine)
    assert backend == "redis"


# --- Blocker 2: rollback preserves state ---------------------------------

def _migration_module():
    path = (Path(__file__).resolve().parents[1]
            / "alembic/versions/20261224_telegram_persistence.py")
    spec = importlib.util.spec_from_file_location("mig_20261224", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_migration(engine, fn):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    with engine.begin() as conn:
        context = MigrationContext.configure(conn)
        with Operations.context(context):
            fn()


def test_downgrade_archives_and_reupgrade_restores_state(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/mig.db")
    mig = _migration_module()
    _run_migration(engine, mig.upgrade)
    with engine.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO telegram_persistence_entries"
            " (namespace, entry_key, payload) VALUES"
            " ('user_data', '42', 'new-state'),"
            " ('__backend__', 'selection', 'marker')"))

    # Rollback path: downgrade with this binary archives, never drops.
    _run_migration(engine, mig.downgrade)
    inspector = sa.inspect(engine)
    assert not inspector.has_table("telegram_persistence_entries")
    assert inspector.has_table("telegram_persistence_entries_archive")
    with engine.connect() as conn:
        rows = conn.execute(sa.text(
            "SELECT namespace, entry_key, payload"
            " FROM telegram_persistence_entries_archive"
            " ORDER BY namespace")).fetchall()
    assert rows == [("__backend__", "selection", "marker"),
                    ("user_data", "42", "new-state")]

    # Repeated downgrade is a no-op; the archive is untouched.
    _run_migration(engine, mig.downgrade)
    assert sa.inspect(engine).has_table(
        "telegram_persistence_entries_archive")

    # Re-upgrade restores every row (marker included, so startup
    # stays on PostgreSQL) and consumes the archive.
    _run_migration(engine, mig.upgrade)
    inspector = sa.inspect(engine)
    assert inspector.has_table("telegram_persistence_entries")
    assert not inspector.has_table("telegram_persistence_entries_archive")
    with engine.connect() as conn:
        rows = conn.execute(sa.text(
            "SELECT namespace, entry_key, payload"
            " FROM telegram_persistence_entries"
            " ORDER BY namespace")).fetchall()
    assert rows == [("__backend__", "selection", "marker"),
                    ("user_data", "42", "new-state")]


def test_empty_downgrade_leaves_no_archive(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/mig2.db")
    mig = _migration_module()
    _run_migration(engine, mig.upgrade)
    _run_migration(engine, mig.downgrade)
    inspector = sa.inspect(engine)
    assert not inspector.has_table("telegram_persistence_entries")
    assert not inspector.has_table("telegram_persistence_entries_archive")


class _Script:
    def __init__(self, down):
        self.down_revision = down


class _Scripts:
    _chain = {
        "20261224_telegram_persistence": _Script("20261220_owner_controls"),
        "20261220_owner_controls": _Script("20261220_backup_schedule"),
        "20261220_backup_schedule": _Script(None),
    }

    def get_revision(self, revision):
        if revision not in self._chain:
            raise KeyError(revision)
        return self._chain[revision]


def _rollback_db(tmp_path, revision, table=None):
    engine = create_engine(f"sqlite:///{tmp_path}/rb.db")
    with engine.begin() as conn:
        conn.execute(sa.text(
            "CREATE TABLE alembic_version (version_num VARCHAR(64))"))
        conn.execute(sa.text("INSERT INTO alembic_version VALUES (:r)"),
                     {"r": revision})
        conn.execute(sa.text(
            "CREATE TABLE owner_surface_controls"
            " (surface_key VARCHAR(64) PRIMARY KEY, state VARCHAR(16))"))
        if table:
            conn.execute(sa.text(
                f"CREATE TABLE {table} (namespace VARCHAR(32),"
                " entry_key VARCHAR(255), payload TEXT)"))
            conn.execute(sa.text(
                f"INSERT INTO {table} VALUES ('user_data', '42', 'x')"))
    return sessionmaker(bind=engine)()


def test_rollback_decision_names_state_preserving_path(tmp_path):
    from capitalguard.application.services import owner_controls as oc
    # Schema at the persistence revision, target predates it: refuse
    # until downgraded, and name the archive/restore path.
    session = _rollback_db(
        tmp_path, "20261224_telegram_persistence",
        table="telegram_persistence_entries")
    decision = oc.rollback_decision(
        session, "20261220_owner_controls", _Scripts())
    assert decision["allowed"] is False
    assert "لا تُحذف بالخفض" in decision["reason"]
    assert "telegram_persistence_entries_archive" in decision["reason"]


def test_rollback_allowed_after_downgrade_with_archived_state(tmp_path):
    from capitalguard.application.services import owner_controls as oc
    session = _rollback_db(
        tmp_path, "20261220_owner_controls",
        table="telegram_persistence_entries_archive")
    decision = oc.rollback_decision(
        session, "20261220_owner_controls", _Scripts())
    assert decision["allowed"] is True
    assert "مؤرشفة لا تُحذف" in decision["reason"]


# --- Blocker 3: awaited price subscription, failure shown -----------------

def _streamer(client):
    from capitalguard.infrastructure.sched.price_streamer import PriceStreamer
    streamer = PriceStreamer.__new__(PriceStreamer)
    streamer._running = True
    streamer.spot_client = None
    streamer._subscribed_symbols = set()
    streamer.client = client
    return streamer


@pytest.mark.asyncio
async def test_required_handoff_awaits_actual_subscription_no_redis(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    from capitalguard.application.services.creation_service import (
        _publish_symbol_event)
    from capitalguard.infrastructure.sched import symbol_events

    subscribed = []

    async def slow_subscribe(symbols):
        await asyncio.sleep(0.05)  # scheduling alone would return first
        subscribed.extend(symbols)

    client = MagicMock()
    client.update_subscriptions = AsyncMock(side_effect=slow_subscribe)
    streamer = _streamer(client)
    symbol_events.register(asyncio.get_running_loop(),
                           streamer._handle_symbol_event)
    try:
        await _publish_symbol_event("BTCUSDT", "Futures", required=True)
        # No sleep after the call: completion was awaited, so the
        # price-flow subscription is already executed here.
        assert streamer._subscribed_symbols == {"BTCUSDT"}
        assert subscribed == ["BTCUSDT"]
    finally:
        symbol_events.unregister(streamer._handle_symbol_event)


@pytest.mark.asyncio
async def test_required_handoff_surfaces_subscription_failure(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    from capitalguard.application.services.creation_service import (
        _publish_symbol_event)
    from capitalguard.infrastructure.sched import symbol_events

    client = MagicMock()
    client.update_subscriptions = AsyncMock(
        side_effect=RuntimeError("ws subscribe failed"))
    streamer = _streamer(client)
    symbol_events.register(asyncio.get_running_loop(),
                           streamer._handle_symbol_event)
    try:
        with pytest.raises(RuntimeError, match="ws subscribe failed"):
            await _publish_symbol_event("ETHUSDT", "Futures", required=True)
        assert streamer._subscribed_symbols == set()
    finally:
        symbol_events.unregister(streamer._handle_symbol_event)


@pytest.mark.asyncio
async def test_required_handoff_surfaces_not_executed(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    from capitalguard.application.services.creation_service import (
        _publish_symbol_event)
    from capitalguard.infrastructure.sched import symbol_events

    client = MagicMock()
    client.update_subscriptions = AsyncMock()
    streamer = _streamer(client)
    streamer._running = False  # handler would silently no-op before
    symbol_events.register(asyncio.get_running_loop(),
                           streamer._handle_symbol_event)
    try:
        with pytest.raises(RuntimeError, match="not executed"):
            await _publish_symbol_event("SOLUSDT", "Futures", required=True)
        client.update_subscriptions.assert_not_awaited()
    finally:
        symbol_events.unregister(streamer._handle_symbol_event)


@pytest.mark.asyncio
async def test_required_handoff_surfaces_timeout(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    from capitalguard.application.services.creation_service import (
        _publish_symbol_event)
    from capitalguard.infrastructure.sched import symbol_events

    async def hanging_handler(action, symbol, market):
        await asyncio.sleep(30)

    symbol_events.register(asyncio.get_running_loop(), hanging_handler)
    try:
        with pytest.raises(TimeoutError):
            await _publish_symbol_event(
                "XRPUSDT", "Futures", required=True, timeout_seconds=0.05)
    finally:
        symbol_events.unregister(hanging_handler)
