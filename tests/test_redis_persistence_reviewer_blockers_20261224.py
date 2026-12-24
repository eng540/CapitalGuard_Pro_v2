"""Reviewer blockers on c27495d3 (Redis-outage PostgreSQL persistence):

1. Sticky backend: state saved in PostgreSQL while Redis is absent
   must survive a later startup after Redis answers again -- a
   successful ping alone never reselects the stale Redis store.
2. Rollback: the previous release reads PTB state only from Redis
   (ptb:v2:*), so downgrading must export the PostgreSQL entries to
   that exact layout (verified by read-back) or refuse outright when
   Redis does not answer -- never strand state in an unread archive.
3. Price subscription: a required symbol handoff succeeds only on
   Binance ACCEPTING the subscription (its result reply bound to the
   request id, or a live tick) through the real WS client -- a
   successful socket send alone never succeeds it; disconnected/
   queued, failed sends, error replies and unacknowledged sends fail
   it, a Redis subscriber count is not an acknowledgement, and the
   tests drive the real client locally without Redis. PLAN-only Spot
   outside the watched scopes claims no aggTrade subscription and
   fails outright while disconnected (named bound).
4. Rollback conversion fences the Core writer before the snapshot
   (ACCESS EXCLUSIVE, held to the DROP commit) and exports to Redis
   in one atomic transaction, so no commit lands between SELECT and
   DROP and no starting old release reads a partial export.
   Conversation-state clearing at startup is the declared exception
   from preservation; /ready names the live PTB backend as a coarse
   enum so 200 alone is not the only backend proof.
"""
import asyncio
import importlib.util
from pathlib import Path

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


# --- Blocker 2: rollback exports state where the old release reads it ---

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


class _OldReleaseRedis:
    """Dict-backed Redis holding exactly the ptb:v2:* layout."""

    def __init__(self, stale=False):
        self.values = {}
        self.hashes = {}
        self.executed_pipelines = []
        if stale:
            self.values["ptb:v2:bot_data"] = b"stale-bot"
            self.hashes["ptb:v2:user_data"] = {b"99": b"stale-user"}

    def ping(self):
        return True

    def delete(self, key):
        self.values.pop(key, None)
        self.hashes.pop(key, None)

    def set(self, key, value):
        self.values[key] = value

    def get(self, key):
        return self.values.get(key)

    def hset(self, key, field, value):
        self.hashes.setdefault(key, {})[field] = value

    def hget(self, key, field):
        return self.hashes.get(key, {}).get(field)

    def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    def pipeline(self, transaction=False):
        return _OldReleasePipeline(self, transaction)


class _OldReleasePipeline:
    """MULTI/EXEC stand-in: queued writes are invisible until
    execute(), exactly the atomicity the export relies on."""

    def __init__(self, redis, transaction):
        self.redis = redis
        self.transaction = transaction
        self.queued = []
        self.snapshot_before_execute = None

    def delete(self, key):
        self.queued.append(("delete", key))

    def set(self, key, value):
        self.queued.append(("set", key, value))

    def hset(self, key, field, value):
        self.queued.append(("hset", key, field, value))

    def execute(self):
        self.snapshot_before_execute = (
            dict(self.redis.values),
            {k: dict(v) for k, v in self.redis.hashes.items()})
        self.redis.executed_pipelines.append(self)
        for op in self.queued:
            if op[0] == "delete":
                self.redis.delete(op[1])
            elif op[0] == "set":
                self.redis.set(op[1], op[2])
            else:
                self.redis.hset(op[1], op[2], op[3])


def _install_redis(monkeypatch, fake):
    import redis
    monkeypatch.setenv("REDIS_URL", "redis://rollback-target/0")
    monkeypatch.setattr(redis, "from_url", lambda *a, **k: fake)


@pytest.mark.asyncio
async def test_downgrade_exports_state_old_release_actually_reads(
        tmp_path, monkeypatch):
    from capitalguard.infrastructure.telegram_persistence import (
        RedisPersistence, dump_persistence)
    engine = create_engine(f"sqlite:///{tmp_path}/mig.db")
    mig = _migration_module()
    _run_migration(engine, mig.upgrade)
    with engine.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO telegram_persistence_entries"
            " (namespace, entry_key, payload) VALUES"
            " ('user_data', '42', :user), ('bot_data', '', :bot),"
            " ('__backend__', 'selection', 'marker')"),
            {"user": dump_persistence({"state": "new"}).decode(),
             "bot": dump_persistence({"mode": "live"}).decode()})

    fake = _OldReleaseRedis(stale=True)
    _install_redis(monkeypatch, fake)
    _run_migration(engine, mig.downgrade)

    # Atomic export: exactly one MULTI/EXEC, and until it executed a
    # starting old release would still have read the whole stale
    # state -- never a partial export.
    assert len(fake.executed_pipelines) == 1
    pipe = fake.executed_pipelines[0]
    assert pipe.transaction is True
    assert pipe.snapshot_before_execute[0]["ptb:v2:bot_data"] == b"stale-bot"

    inspector = sa.inspect(engine)
    assert not inspector.has_table("telegram_persistence_entries")
    assert not inspector.has_table("telegram_persistence_entries_archive")
    # Read it back through the previous release's own layout/semantics:
    # the exported state is there, stale pre-transition entries and
    # the sticky marker are not.
    old = RedisPersistence(fake)
    assert await old.get_user_data() == {42: {"state": "new"}}
    assert await old.get_bot_data() == {"mode": "live"}
    assert fake.get("ptb:v2:bot_data") == dump_persistence({"mode": "live"})

    # Re-upgrade after the rollback: no marker/archive resurrects
    # PostgreSQL over the Redis state the old release maintained.
    _run_migration(engine, mig.upgrade)
    assert sa.inspect(engine).has_table("telegram_persistence_entries")
    with engine.connect() as conn:
        assert conn.execute(sa.text(
            "SELECT count(*) FROM telegram_persistence_entries")
        ).scalar() == 0


def test_downgrade_refuses_and_preserves_state_without_redis(
        tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path}/mig-noredis.db")
    mig = _migration_module()
    _run_migration(engine, mig.upgrade)
    with engine.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO telegram_persistence_entries"
            " (namespace, entry_key, payload) VALUES"
            " ('user_data', '42', 'new-state')"))

    # No REDIS_URL: refuse, drop nothing.
    monkeypatch.delenv("REDIS_URL", raising=False)
    with pytest.raises(RuntimeError, match="downgrade refused"):
        _run_migration(engine, mig.downgrade)
    assert sa.inspect(engine).has_table("telegram_persistence_entries")

    # Redis set but not answering: same refusal, state intact.
    import redis

    def dead(*a, **k):
        raise ConnectionError("redis down")

    monkeypatch.setenv("REDIS_URL", "redis://dead/0")
    monkeypatch.setattr(redis, "from_url", dead)
    with pytest.raises(RuntimeError, match="downgrade refused"):
        _run_migration(engine, mig.downgrade)
    with engine.connect() as conn:
        rows = conn.execute(sa.text(
            "SELECT namespace, entry_key, payload"
            " FROM telegram_persistence_entries")).fetchall()
    assert rows == [("user_data", "42", "new-state")]


def test_empty_downgrade_leaves_no_archive_and_skips_redis(
        tmp_path, monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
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


def test_rollback_decision_names_redis_export_path(tmp_path):
    from capitalguard.application.services import owner_controls as oc
    # Schema at the persistence revision, target predates it: refuse
    # until downgraded, and name the export-to-Redis path.
    session = _rollback_db(
        tmp_path, "20261224_telegram_persistence",
        table="telegram_persistence_entries")
    decision = oc.rollback_decision(
        session, "20261220_owner_controls", _Scripts())
    assert decision["allowed"] is False
    assert "لا تُحذف بالخفض" in decision["reason"]
    assert "ptb:v2:*" in decision["reason"]


def test_rollback_refused_while_state_stranded_in_postgres(tmp_path):
    from capitalguard.application.services import owner_controls as oc
    # Already downgraded schema, but a legacy archive still holds
    # state the target cannot read: refuse, naming the export path,
    # instead of stranding it.
    session = _rollback_db(
        tmp_path, "20261220_owner_controls",
        table="telegram_persistence_entries_archive")
    decision = oc.rollback_decision(
        session, "20261220_owner_controls", _Scripts())
    assert decision["allowed"] is False
    assert "ptb:v2:*" in decision["reason"]


# --- Blocker 3: actual subscription result from the real client ---------

def _real_streamer():
    """PriceStreamer wired to the REAL BinanceWSClient (no mocks of
    the disputed path); only the socket object is a local stand-in."""
    from capitalguard.infrastructure.market.ws_client import BinanceWSClient
    from capitalguard.infrastructure.sched.price_streamer import PriceStreamer
    streamer = PriceStreamer.__new__(PriceStreamer)
    streamer._running = True
    streamer.spot_client = None
    streamer.spot_enabled = False
    streamer.plan_evidence = None
    streamer.active_triggers_ref = {}
    streamer._subscribed_symbols = set()
    streamer._subscribed_spot = set()
    streamer.client = BinanceWSClient()
    return streamer


class _Socket:
    """Local socket stand-in answering like Binance: a result reply
    bound to the request id (``ack``), an error reply (``reject``),
    or silence (``ack=False``) -- send success alone proves nothing."""

    def __init__(self, fail=False, ack=True, reject=False):
        self.sent = []
        self.fail = fail
        self.ack = ack
        self.reject = reject
        self.client = None

    async def send(self, raw):
        if self.fail:
            raise OSError("socket send failed")
        import json
        message = json.loads(raw)
        self.sent.append(message)
        if self.client is not None and self.reject:
            self.client._handle_agg_subscription_result(
                {"error": {"code": -1100}, "code": -1100,
                 "id": message["id"]})
        elif self.client is not None and self.ack:
            self.client._handle_agg_subscription_result(
                {"result": None, "id": message["id"]})


@pytest.mark.asyncio
async def test_required_handoff_real_client_connected_send(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    from capitalguard.application.services.creation_service import (
        _publish_symbol_event)
    from capitalguard.infrastructure.sched import symbol_events

    streamer = _real_streamer()
    socket = _Socket()
    socket.client = streamer.client
    streamer.client.ws = socket
    streamer.client._connected = True
    symbol_events.register(asyncio.get_running_loop(),
                           streamer._handle_symbol_event)
    try:
        await _publish_symbol_event("BTCUSDT", "Futures", required=True)
    finally:
        symbol_events.unregister(streamer._handle_symbol_event)
    assert socket.sent == [{"method": "SUBSCRIBE",
                            "params": ["btcusdt@aggTrade"], "id": 1000001}]
    # Acceptance proven by Binance's reply, not by the send.
    assert streamer.client._pending_subscribe == set()
    assert streamer.client._verified_subscribe == {"btcusdt"}


@pytest.mark.asyncio
async def test_required_handoff_real_client_disconnected_fails(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    from capitalguard.application.services.creation_service import (
        _publish_symbol_event)
    from capitalguard.infrastructure.sched import symbol_events

    streamer = _real_streamer()  # real client, no socket at all
    symbol_events.register(asyncio.get_running_loop(),
                           streamer._handle_symbol_event)
    try:
        with pytest.raises(RuntimeError, match="not accepted"):
            await _publish_symbol_event("BTCUSDT", "Futures", required=True)
    finally:
        symbol_events.unregister(streamer._handle_symbol_event)
    # Queued for recovery, never claimed subscribed.
    assert streamer.client.current_symbols == {"btcusdt"}
    assert streamer.client._pending_subscribe == {"btcusdt"}


@pytest.mark.asyncio
async def test_required_handoff_real_client_send_failure_then_retry(
        monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    from capitalguard.application.services.creation_service import (
        _publish_symbol_event)
    from capitalguard.infrastructure.sched import symbol_events

    streamer = _real_streamer()
    socket = _Socket(fail=True)
    socket.client = streamer.client
    streamer.client.ws = socket
    streamer.client._connected = True
    symbol_events.register(asyncio.get_running_loop(),
                           streamer._handle_symbol_event)
    try:
        with pytest.raises(RuntimeError, match="not accepted"):
            await _publish_symbol_event("ETHUSDT", "Futures", required=True)
        assert socket.sent == []
        # The failed send stayed pending: the retry actually resends
        # instead of reporting the queued symbol as subscribed.
        socket.fail = False
        await _publish_symbol_event("ETHUSDT", "Futures", required=True)
    finally:
        symbol_events.unregister(streamer._handle_symbol_event)
    assert socket.sent == [{"method": "SUBSCRIBE",
                            "params": ["ethusdt@aggTrade"], "id": 1000002}]
    assert streamer.client._pending_subscribe == set()


@pytest.mark.asyncio
async def test_required_handoff_spot_real_client_disconnected(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    from capitalguard.application.services.creation_service import (
        _publish_symbol_event)
    from capitalguard.infrastructure.market.ws_client import (
        BinanceSpotWSClient)
    from capitalguard.infrastructure.sched import symbol_events

    streamer = _real_streamer()
    streamer.spot_client = BinanceSpotWSClient()  # real, disconnected
    symbol_events.register(asyncio.get_running_loop(),
                           streamer._handle_symbol_event)
    try:
        with pytest.raises(RuntimeError, match="not accepted"):
            await _publish_symbol_event("SOLUSDT", "Spot", required=True)
    finally:
        symbol_events.unregister(streamer._handle_symbol_event)


@pytest.mark.asyncio
async def test_redis_subscriber_count_is_not_an_acknowledgement(monkeypatch):
    # No local handler at all, but Redis reports 3 subscribers: a
    # required handoff must still fail -- none of them proved the
    # subscription executed.
    import sys
    import types
    from capitalguard.application.services.creation_service import (
        _publish_symbol_event)
    from capitalguard.infrastructure.sched import symbol_events
    assert symbol_events.listener_count() == 0

    class _Pub:
        async def publish(self, channel, payload):
            return 3

        async def aclose(self):
            pass

    fake_asyncio_redis = types.SimpleNamespace(
        from_url=lambda *a, **k: _Pub())
    monkeypatch.setitem(sys.modules, "redis.asyncio", fake_asyncio_redis)
    monkeypatch.setenv("REDIS_URL", "redis://somewhere/0")
    with pytest.raises(RuntimeError, match="not an acknowledgement"):
        await _publish_symbol_event("XRPUSDT", "Futures", required=True)


@pytest.mark.asyncio
async def test_required_handoff_surfaces_not_executed(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    from capitalguard.application.services.creation_service import (
        _publish_symbol_event)
    from capitalguard.infrastructure.sched import symbol_events

    streamer = _real_streamer()
    streamer._running = False  # handler would silently no-op before
    symbol_events.register(asyncio.get_running_loop(),
                           streamer._handle_symbol_event)
    try:
        with pytest.raises(RuntimeError, match="not accepted"):
            await _publish_symbol_event("SOLUSDT", "Futures", required=True)
        assert streamer.client.current_symbols == set()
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


@pytest.mark.asyncio
async def test_send_success_without_binance_ack_fails_handoff(monkeypatch):
    # The socket send succeeds but Binance never replies: acceptance
    # is not proven, the required handoff must fail (shadow stays),
    # and the symbol stays pending. A late reply then proves it and
    # the retry succeeds without a duplicate resend.
    monkeypatch.delenv("REDIS_URL", raising=False)
    from capitalguard.application.services.creation_service import (
        _publish_symbol_event)
    from capitalguard.infrastructure.sched import symbol_events

    streamer = _real_streamer()
    streamer.client._ACK_TIMEOUT = 0.05
    socket = _Socket(ack=False)
    socket.client = streamer.client
    streamer.client.ws = socket
    streamer.client._connected = True
    symbol_events.register(asyncio.get_running_loop(),
                           streamer._handle_symbol_event)
    try:
        with pytest.raises(RuntimeError, match="not accepted"):
            await _publish_symbol_event("BTCUSDT", "Futures", required=True)
        assert len(socket.sent) == 1  # sent, yet not claimed subscribed
        assert streamer.client._pending_subscribe == {"btcusdt"}
        assert streamer.client._verified_subscribe == set()
        # Binance's late result reply, bound by request id.
        streamer.client._handle_agg_subscription_result(
            {"result": None, "id": socket.sent[0]["id"]})
        await _publish_symbol_event("BTCUSDT", "Futures", required=True)
    finally:
        symbol_events.unregister(streamer._handle_symbol_event)
    assert len(socket.sent) == 1  # proven acceptance: no duplicate resend
    assert streamer.client._verified_subscribe == {"btcusdt"}


@pytest.mark.asyncio
async def test_binance_error_reply_fails_and_retry_resends(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    from capitalguard.application.services.creation_service import (
        _publish_symbol_event)
    from capitalguard.infrastructure.sched import symbol_events

    streamer = _real_streamer()
    socket = _Socket(reject=True)
    socket.client = streamer.client
    streamer.client.ws = socket
    streamer.client._connected = True
    symbol_events.register(asyncio.get_running_loop(),
                           streamer._handle_symbol_event)
    try:
        with pytest.raises(RuntimeError, match="not accepted"):
            await _publish_symbol_event("ETHUSDT", "Futures", required=True)
        assert streamer.client._pending_subscribe == {"ethusdt"}
        socket.reject = False  # venue accepts the retry
        await _publish_symbol_event("ETHUSDT", "Futures", required=True)
    finally:
        symbol_events.unregister(streamer._handle_symbol_event)
    assert [m["params"] for m in socket.sent] == [["ethusdt@aggTrade"]] * 2
    assert socket.sent[0]["id"] != socket.sent[1]["id"]  # fresh request id
    assert streamer.client._pending_subscribe == set()


@pytest.mark.asyncio
async def test_plan_only_spot_outside_watched_never_succeeds_disconnected(
        monkeypatch):
    # Named PLAN bound: no aggTrade subscription is intended or
    # claimed for a PLAN-only symbol outside the watched scopes, and
    # on a disconnected socket the handoff fails outright instead of
    # returning True into a dead socket (shadow stays for retry).
    monkeypatch.delenv("REDIS_URL", raising=False)
    from capitalguard.application.services.creation_service import (
        _publish_symbol_event)
    from capitalguard.infrastructure.market.ws_client import (
        BinanceSpotWSClient)
    from capitalguard.infrastructure.sched import symbol_events

    streamer = _real_streamer()
    streamer.spot_client = BinanceSpotWSClient()  # real, disconnected
    streamer.active_triggers_ref = {
        "ADAUSDT:Spot": [{"native_order_kind": "PLAN"}]}
    symbol_events.register(asyncio.get_running_loop(),
                           streamer._handle_symbol_event)
    try:
        with pytest.raises(RuntimeError, match="not accepted"):
            await _publish_symbol_event("ADAUSDT", "Spot", required=True)
        # Connected: the bounded claim succeeds and still sends NO
        # aggTrade subscription for the PLAN-only symbol.
        socket = _Socket()
        socket.client = streamer.spot_client
        streamer.spot_client.ws = socket
        streamer.spot_client._connected = True
        await _publish_symbol_event("ADAUSDT", "Spot", required=True)
        assert socket.sent == []
    finally:
        symbol_events.unregister(streamer._handle_symbol_event)


def test_writer_fence_statements():
    mig = _migration_module()
    tables = ["telegram_persistence_entries_archive",
              "telegram_persistence_entries"]
    assert mig._writer_fence_statements("postgresql", tables) == [
        "LOCK TABLE telegram_persistence_entries IN ACCESS EXCLUSIVE MODE",
        "LOCK TABLE telegram_persistence_entries_archive"
        " IN ACCESS EXCLUSIVE MODE",
    ]
    assert mig._writer_fence_statements("sqlite", tables) == []


@pytest.mark.asyncio
async def test_conversations_clear_is_the_declared_exception(pg):
    # Startup clearing removes ONLY conversations; user state (the
    # preserved namespaces) survives on the PostgreSQL backend.
    factory, engine = pg
    persistence = PostgresPersistence(session_factory=factory, engine=engine)
    await persistence.update_user_data(42, {"state": "kept"})
    await persistence.update_conversation("conv", (1, 2), "in-progress")
    await persistence.clear_conversations()
    assert await persistence.get_conversations("conv") == {}
    assert await persistence.get_user_data() == {42: {"state": "kept"}}


def test_ready_names_live_persistence_backend():
    # /ready evidence: the coarse backend enum is checkable in the
    # detail and the public summary; an unknown value discloses
    # nothing (None), never a URL or credential.
    from fastapi import HTTPException

    from capitalguard.interfaces.api import main as main_module

    previous = getattr(main_module.app.state, "ptb_persistence_backend",
                       None)
    try:
        main_module.app.state.ptb_persistence_backend = "postgresql"
        _ready, detail = main_module._readiness_detail()
        assert detail["checks"]["ptb_persistence_backend"] == "postgresql"
        try:
            summary = main_module.readiness_check()
        except HTTPException as raised:
            summary = raised.detail
        assert summary["ptb_persistence_backend"] == "postgresql"
        main_module.app.state.ptb_persistence_backend = "redis://secret@host/0"
        _ready, detail = main_module._readiness_detail()
        assert detail["checks"]["ptb_persistence_backend"] is None
    finally:
        main_module.app.state.ptb_persistence_backend = previous
