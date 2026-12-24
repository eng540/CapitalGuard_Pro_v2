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
5. Atomic deletion/import: delete+tombstone commit in one
   transaction and the baseline import merges under a writer fence
   in one transaction, so a failure between those steps, or a
   writer racing the import, never resurrects a deleted entry.
6. Overlapping boots: the durable marker is re-read inside the
   fenced import transaction, so a boot that read stale Redis
   before another boot (or the rollback preservation) committed
   the import exits without merging -- a row deleted between the
   two commits, tombstoned or not, never reappears. The fence
   wait itself is bounded by an explicit lock timeout.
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
            " ('__backend__', 'selection', :marker)"),
            {"user": dump_persistence({"state": "new"}).decode(),
             "bot": dump_persistence({"mode": "live"}).decode(),
             # Baseline already imported: PostgreSQL is the whole
             # state, so stale Redis entries must not resurrect.
             "marker": dump_persistence(
                 {"backend": "postgresql", "sticky": True,
                  "redis_baseline": "imported"}).decode()})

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


# --- Round 2 blocker 1: ACK proof/suppression bound to current intent ---

def _manual_client():
    from capitalguard.infrastructure.market.ws_client import BinanceWSClient
    client = BinanceWSClient()
    socket = _Socket(ack=False)  # replies delivered by hand, late
    socket.client = client
    client.ws = socket
    client._connected = True
    return client, socket


def _ack(client, request_id):
    client._handle_agg_subscription_result(
        {"result": None, "id": request_id})


@pytest.mark.asyncio
async def test_remove_readd_late_ack_on_one_connection():
    # SUBSCRIBE pending, remove, quickly re-add: the new intent must
    # actually be SENT (the superseded SUBSCRIBE/UNSUBSCRIBE must not
    # suppress it), and late replies to the old commands must not
    # clear the new pending intent or claim acceptance.
    client, socket = _manual_client()
    assert await client.update_subscriptions(["BTCUSDT"]) is False
    assert await client.update_subscriptions([]) is False
    assert await client.update_subscriptions(["BTCUSDT"]) is False
    assert [m["method"] for m in socket.sent] == [
        "SUBSCRIBE", "UNSUBSCRIBE", "SUBSCRIBE"]
    ids = [m["id"] for m in socket.sent]
    assert len(set(ids)) == 3
    assert client._pending_subscribe == {"btcusdt"}
    assert client._pending_unsubscribe == set()
    # Late replies to the superseded commands, in socket order.
    _ack(client, ids[0])
    assert client._pending_subscribe == {"btcusdt"}
    assert client._verified_subscribe == set()
    assert await client.update_subscriptions(["BTCUSDT"]) is False
    _ack(client, ids[1])
    assert client._pending_subscribe == {"btcusdt"}
    assert await client.update_subscriptions(["BTCUSDT"]) is False
    assert len(socket.sent) == 3  # current request still suppresses dup
    # Only the current command's reply proves acceptance.
    _ack(client, ids[2])
    assert client._pending_subscribe == set()
    assert client._verified_subscribe == {"btcusdt"}
    assert await client.update_subscriptions(["BTCUSDT"]) is True


@pytest.mark.asyncio
async def test_old_ack_never_clears_new_unsubscribe_pending():
    # Final intent is removal; replies to every earlier command must
    # leave the current UNSUBSCRIBE pending (never True) until its
    # own reply arrives.
    client, socket = _manual_client()
    assert await client.update_subscriptions(["BTCUSDT"]) is False
    _ack(client, socket.sent[0]["id"])
    assert await client.update_subscriptions(["BTCUSDT"]) is True
    assert await client.update_subscriptions([]) is False   # UNSUB #2
    assert await client.update_subscriptions(["BTCUSDT"]) is False  # SUB #3
    assert await client.update_subscriptions([]) is False   # UNSUB #4
    assert [m["method"] for m in socket.sent] == [
        "SUBSCRIBE", "UNSUBSCRIBE", "SUBSCRIBE", "UNSUBSCRIBE"]
    assert client._pending_unsubscribe == {"btcusdt"}
    for message in socket.sent[1:3]:  # late replies to #2 and #3
        _ack(client, message["id"])
        assert client._pending_unsubscribe == {"btcusdt"}
        assert await client.update_subscriptions([]) is False
    _ack(client, socket.sent[3]["id"])
    assert client._pending_unsubscribe == set()
    assert client._verified_subscribe == set()
    assert await client.update_subscriptions([]) is True


@pytest.mark.asyncio
async def test_batch_ack_applies_per_symbol_intent():
    # One SUBSCRIBE covers two symbols; removing one before the reply
    # retires only that symbol from the request: the reply still
    # proves the kept symbol and proves nothing for the removed one.
    client, socket = _manual_client()
    assert await client.update_subscriptions(
        ["BTCUSDT", "ETHUSDT"]) is False
    assert await client.update_subscriptions(["ETHUSDT"]) is False
    assert [m["method"] for m in socket.sent] == [
        "SUBSCRIBE", "UNSUBSCRIBE"]
    _ack(client, socket.sent[0]["id"])
    assert client._pending_subscribe == set()
    assert client._verified_subscribe == {"ethusdt"}
    assert client._pending_unsubscribe == {"btcusdt"}
    assert await client.update_subscriptions(["ETHUSDT"]) is False
    _ack(client, socket.sent[1]["id"])
    assert await client.update_subscriptions(["ETHUSDT"]) is True


@pytest.mark.asyncio
async def test_tick_proof_then_venue_rejection_repends():
    # A tick clears pending for the current generation, but the
    # venue then rejects that generation's SUBSCRIBE: the symbol
    # re-pends instead of staying claimed-subscribed.
    client, socket = _manual_client()
    assert await client.update_subscriptions(["BTCUSDT"]) is False
    client._mark_symbol_accepted("btcusdt")
    assert client._pending_subscribe == set()
    client._handle_agg_subscription_result(
        {"error": {"code": -1100}, "code": -1100,
         "id": socket.sent[0]["id"]})
    assert client._pending_subscribe == {"btcusdt"}
    assert client._verified_subscribe == set()
    assert await client.update_subscriptions(["BTCUSDT"]) is False
    assert len(socket.sent) == 2  # resent after rejection
    _ack(client, socket.sent[1]["id"])
    assert await client.update_subscriptions(["BTCUSDT"]) is True


# --- Round 2 blocker 2: first-transition Redis baseline preserved ---

async def _seed_baseline(fake):
    from capitalguard.infrastructure.telegram_persistence import (
        RedisPersistence)
    old = RedisPersistence(fake)
    await old.update_user_data(42, {"state": "redis-user-42"})
    await old.update_user_data(7, {"state": "redis-user-7"})
    await old.update_chat_data(-100, {"pinned": "redis-chat"})
    await old.update_bot_data({"mode": "redis-bot"})
    await old.update_callback_data({(1, 2): "redis-callback"})
    await old.update_conversation("creation", (7, 42), 3)
    return old


def _redis_down(monkeypatch):
    import redis

    def dead(*a, **k):
        raise ConnectionError("redis down")

    monkeypatch.setattr(redis, "from_url", dead)


@pytest.mark.asyncio
async def test_first_outage_recovery_imports_four_namespaces(
        pg, monkeypatch):
    factory, engine = pg
    fake = _OldReleaseRedis()
    await _seed_baseline(fake)

    # First outage: Redis unreachable, PostgreSQL takes over with a
    # pending baseline. During the outage one user is overwritten,
    # one deleted, a new chat appears; bot/callback untouched.
    _redis_down(monkeypatch)
    first, backend = build_startup_persistence(
        redis_url="redis://down/0", session_factory=factory, engine=engine)
    assert backend == "postgresql"
    assert first.baseline_pending() is True
    await first.update_user_data(42, {"state": "postgres-user-42"})
    await first.drop_user_data(7)
    await first.update_chat_data(-200, {"pinned": "postgres-chat"})

    # Redis returns: sticky PostgreSQL, and the pre-outage baseline
    # is imported under the outage writes -- all four namespaces.
    _install_redis(monkeypatch, fake)
    second, backend = build_startup_persistence(
        redis_url="redis://back/0", session_factory=factory, engine=engine)
    assert backend == "postgresql"
    assert second.baseline_pending() is False
    assert await second.get_user_data() == {
        42: {"state": "postgres-user-42"}}  # PG wins; deleted 7 stays gone
    assert await second.get_chat_data() == {
        -100: {"pinned": "redis-chat"},
        -200: {"pinned": "postgres-chat"}}
    assert await second.get_bot_data() == {"mode": "redis-bot"}
    assert await second.get_callback_data() == {(1, 2): "redis-callback"}

    # Imported once only: later deletions never resurrect from the
    # stale Redis copy at a following startup.
    await second.drop_user_data(42)
    third, _ = build_startup_persistence(
        redis_url="redis://back/0", session_factory=factory, engine=engine)
    assert await third.get_user_data() == {}


@pytest.mark.asyncio
async def test_marker_only_downgrade_preserves_redis_state(
        tmp_path, monkeypatch):
    # Marker-only PostgreSQL (transition recorded, nothing written,
    # baseline never imported): downgrading must not export an empty
    # snapshot over the original Redis keys.
    from capitalguard.infrastructure.telegram_persistence import (
        RedisPersistence, dump_persistence)
    engine = create_engine(f"sqlite:///{tmp_path}/mig-marker.db")
    mig = _migration_module()
    _run_migration(engine, mig.upgrade)
    with engine.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO telegram_persistence_entries"
            " (namespace, entry_key, payload) VALUES"
            " ('__backend__', 'selection', :marker)"),
            {"marker": dump_persistence(
                {"backend": "postgresql", "sticky": True,
                 "redis_baseline": "pending"}).decode()})
    fake = _OldReleaseRedis()
    await _seed_baseline(fake)
    _install_redis(monkeypatch, fake)
    _run_migration(engine, mig.downgrade)

    assert not sa.inspect(engine).has_table("telegram_persistence_entries")
    old = RedisPersistence(fake)
    assert await old.get_user_data() == {
        42: {"state": "redis-user-42"}, 7: {"state": "redis-user-7"}}
    assert await old.get_chat_data() == {-100: {"pinned": "redis-chat"}}
    assert await old.get_bot_data() == {"mode": "redis-bot"}
    assert await old.get_callback_data() == {(1, 2): "redis-callback"}


@pytest.mark.asyncio
async def test_pending_downgrade_merges_partial_postgres_state(
        tmp_path, monkeypatch):
    # Partial PostgreSQL snapshot + pending baseline: the downgrade
    # export merges the Redis-only remainder under the PostgreSQL
    # writes, and an outage deletion (tombstone) stays deleted.
    from capitalguard.infrastructure.telegram_persistence import (
        RedisPersistence, dump_persistence)
    engine = create_engine(f"sqlite:///{tmp_path}/mig-merge.db")
    mig = _migration_module()
    _run_migration(engine, mig.upgrade)
    with engine.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO telegram_persistence_entries"
            " (namespace, entry_key, payload) VALUES"
            " ('__backend__', 'selection', :marker),"
            " ('user_data', '42', :user),"
            " ('__tombstone__', 'user_data:7', 'true')"),
            {"marker": dump_persistence(
                {"backend": "postgresql", "sticky": True,
                 "redis_baseline": "pending"}).decode(),
             "user": dump_persistence(
                 {"state": "postgres-user-42"}).decode()})
    fake = _OldReleaseRedis()
    await _seed_baseline(fake)
    _install_redis(monkeypatch, fake)
    _run_migration(engine, mig.downgrade)

    old = RedisPersistence(fake)
    assert await old.get_user_data() == {42: {"state": "postgres-user-42"}}
    assert await old.get_chat_data() == {-100: {"pinned": "redis-chat"}}
    assert await old.get_bot_data() == {"mode": "redis-bot"}
    assert await old.get_callback_data() == {(1, 2): "redis-callback"}


@pytest.mark.asyncio
async def test_first_transition_imports_when_readable_despite_ping(
        pg, monkeypatch):
    # Ping fails but reads work: the baseline imports at the first
    # transition itself instead of waiting for a later startup.
    factory, engine = pg
    fake = _OldReleaseRedis()
    await _seed_baseline(fake)

    def ping_dead():
        raise ConnectionError("ping blocked")

    fake.ping = ping_dead
    _install_redis(monkeypatch, fake)
    persistence, backend = build_startup_persistence(
        redis_url="redis://ping-blocked/0",
        session_factory=factory, engine=engine)
    assert backend == "postgresql"
    assert persistence.baseline_pending() is False
    assert await persistence.get_bot_data() == {"mode": "redis-bot"}
    assert (await persistence.get_user_data())[42] == {
        "state": "redis-user-42"}


@pytest.mark.asyncio
async def test_baseline_import_skips_unreadable_payloads(pg, monkeypatch):
    # A payload the codec cannot decode is skipped and counted, not
    # imported to poison getters; readable namespaces still import
    # and the baseline completes.
    factory, engine = pg
    fake = _OldReleaseRedis()
    await _seed_baseline(fake)
    fake.hashes["ptb:v2:user_data"][b"99"] = b"not-codec-json"

    _redis_down(monkeypatch)
    first, _ = build_startup_persistence(
        redis_url="redis://down/0", session_factory=factory, engine=engine)
    assert first.baseline_pending() is True
    _install_redis(monkeypatch, fake)
    second, backend = build_startup_persistence(
        redis_url="redis://back/0", session_factory=factory, engine=engine)
    assert backend == "postgresql"
    assert second.baseline_pending() is False
    users = await second.get_user_data()
    assert 99 not in users and users[42] == {"state": "redis-user-42"}
    assert await second.get_bot_data() == {"mode": "redis-bot"}


# --- Round 3 blocker 1: tick proof bound to the latest intent ---

@pytest.mark.asyncio
async def test_stale_tick_after_remove_readd_never_proves():
    # Subscribe proven, removal proven (last accepted command is the
    # UNSUBSCRIBE), re-add pending: a tick buffered from the earlier
    # subscription must not clear the new pending intent, resolve
    # its waiter, or let update_subscriptions return True. Only the
    # current SUBSCRIBE's own reply proves it.
    client, socket = _manual_client()
    assert await client.update_subscriptions(["BTCUSDT"]) is False
    _ack(client, socket.sent[0]["id"])
    assert await client.update_subscriptions(["BTCUSDT"]) is True
    assert await client.update_subscriptions([]) is False
    _ack(client, socket.sent[1]["id"])  # UNSUBSCRIBE accepted
    assert await client.update_subscriptions([]) is True
    assert await client.update_subscriptions(["BTCUSDT"]) is False
    assert [m["method"] for m in socket.sent] == [
        "SUBSCRIBE", "UNSUBSCRIBE", "SUBSCRIBE"]
    client._mark_symbol_accepted("btcusdt")  # stale tick arrives
    assert client._pending_subscribe == {"btcusdt"}
    assert client._verified_subscribe == set()
    assert await client.update_subscriptions(["BTCUSDT"]) is False
    assert len(socket.sent) == 3  # current request still in flight
    _ack(client, socket.sent[2]["id"])
    assert client._pending_subscribe == set()
    assert client._verified_subscribe == {"btcusdt"}
    assert await client.update_subscriptions(["BTCUSDT"]) is True


@pytest.mark.asyncio
async def test_stale_tick_does_not_resolve_wait_ack_waiter():
    # Same stale tick while a wait_ack handoff is awaiting proof:
    # the waiter stays unresolved until the current reply arrives.
    client, socket = _manual_client()
    assert await client.update_subscriptions(["BTCUSDT"]) is False
    _ack(client, socket.sent[0]["id"])
    assert await client.update_subscriptions([]) is False
    _ack(client, socket.sent[1]["id"])
    waiter = asyncio.create_task(
        client.update_subscriptions(["BTCUSDT"], wait_ack=True))
    await asyncio.sleep(0.05)
    assert not waiter.done()
    client._mark_symbol_accepted("btcusdt")  # stale tick
    await asyncio.sleep(0.05)
    assert not waiter.done()
    assert client._pending_subscribe == {"btcusdt"}
    _ack(client, socket.sent[2]["id"])
    assert await asyncio.wait_for(waiter, timeout=1) is True


@pytest.mark.asyncio
async def test_tick_proof_eligible_again_on_fresh_socket():
    # Removal blocks tick proof only on that socket: after socket
    # loss the next socket holds no earlier subscription, so a tick
    # there proves the replayed subscription again (the working
    # first-subscription tick proof is not ended).
    client, socket = _manual_client()
    assert await client.update_subscriptions(["BTCUSDT"]) is False
    _ack(client, socket.sent[0]["id"])
    assert await client.update_subscriptions([]) is False
    _ack(client, socket.sent[1]["id"])
    assert await client.update_subscriptions(["BTCUSDT"]) is False
    client._mark_symbol_accepted("btcusdt")
    assert client._pending_subscribe == {"btcusdt"}  # stale: blocked
    # Socket loss, as the listen loop's finally leaves it, then the
    # replay on a fresh socket.
    client._fail_agg_requests()
    client._pending_subscribe = {"btcusdt"}
    client._mark_symbol_accepted("btcusdt")
    assert client._pending_subscribe == set()
    assert client._verified_subscribe == {"btcusdt"}


# --- Round 3 blocker 2: baseline preserved durably before any delete ---

class _PartialExecRedis(_OldReleaseRedis):
    """Redis whose first MULTI/EXEC applies the deletes and then
    fails the writes -- EXEC does not roll back command errors, so
    the live keys are left depleted exactly as a real failed export
    leaves them."""

    def __init__(self):
        super().__init__()
        self.fail_next_execute = True

    def pipeline(self, transaction=False):
        outer = self

        class _Pipe(_OldReleasePipeline):
            def execute(self):
                if outer.fail_next_execute:
                    outer.fail_next_execute = False
                    self.snapshot_before_execute = (
                        dict(outer.values),
                        {k: dict(v) for k, v in outer.hashes.items()})
                    outer.executed_pipelines.append(self)
                    for op in self.queued:
                        if op[0] == "delete":
                            outer.delete(op[1])
                    return  # writes failed; deletes already landed
                return super().execute()

        return _Pipe(self, transaction)


@pytest.mark.asyncio
async def test_failed_baseline_export_preserves_and_retry_is_truthful(
        tmp_path, monkeypatch):
    # Pending baseline + partial PostgreSQL state. The export's
    # deletes land but its writes fail: the downgrade refuses, the
    # live Redis keys are depleted, yet nothing is lost -- the
    # baseline was preserved into PostgreSQL and committed before
    # any delete -- and the retry exports that complete snapshot
    # instead of merging from the depleted Redis.
    from capitalguard.infrastructure.telegram_persistence import (
        RedisPersistence, dump_persistence)
    engine = create_engine(f"sqlite:///{tmp_path}/mig-partial.db")
    mig = _migration_module()
    _run_migration(engine, mig.upgrade)
    with engine.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO telegram_persistence_entries"
            " (namespace, entry_key, payload) VALUES"
            " ('__backend__', 'selection', :marker),"
            " ('user_data', '42', :user),"
            " ('__tombstone__', 'user_data:7', 'true')"),
            {"marker": dump_persistence(
                {"backend": "postgresql", "sticky": True,
                 "redis_baseline": "pending"}).decode(),
             "user": dump_persistence(
                 {"state": "postgres-user-42"}).decode()})
    fake = _PartialExecRedis()
    await _seed_baseline(fake)
    _install_redis(monkeypatch, fake)

    with pytest.raises(RuntimeError, match="read-back mismatch"):
        _run_migration(engine, mig.downgrade)

    # Live Redis really is depleted by the failed export...
    assert fake.hgetall("ptb:v2:user_data") == {}
    assert fake.get("ptb:v2:bot_data") is None
    # ...but PostgreSQL survived the rollback holding the baseline
    # entries (committed preservation), PostgreSQL's own newer
    # entry, no tombstoned entry, and the imported marker.
    assert sa.inspect(engine).has_table("telegram_persistence_entries")
    with engine.connect() as conn:
        rows = {(ns, key): payload for ns, key, payload in conn.execute(
            sa.text("SELECT namespace, entry_key, payload"
                    " FROM telegram_persistence_entries"))}
    assert rows[("user_data", "42")] == dump_persistence(
        {"state": "postgres-user-42"}).decode()
    assert ("user_data", "7") not in rows  # tombstoned deletion held
    assert rows[("chat_data", "-100")] == dump_persistence(
        {"pinned": "redis-chat"}).decode()
    assert rows[("bot_data", "")] == dump_persistence(
        {"mode": "redis-bot"}).decode()
    assert rows[("callback_data", "")] == dump_persistence(
        {(1, 2): "redis-callback"}).decode()
    assert mig._baseline_pending(rows) is False
    assert not any(ns == "__tombstone__" for ns, _ in rows)

    # Retry against the depleted Redis: succeeds truthfully from
    # the complete PostgreSQL snapshot, baseline included.
    _run_migration(engine, mig.downgrade)
    assert not sa.inspect(engine).has_table("telegram_persistence_entries")
    old = RedisPersistence(fake)
    assert await old.get_user_data() == {42: {"state": "postgres-user-42"}}
    assert await old.get_chat_data() == {-100: {"pinned": "redis-chat"}}
    assert await old.get_bot_data() == {"mode": "redis-bot"}
    assert await old.get_callback_data() == {(1, 2): "redis-callback"}


@pytest.mark.asyncio
async def test_non_utf8_baseline_refuses_before_any_delete(
        tmp_path, monkeypatch):
    # A baseline entry that cannot be preserved in PostgreSQL text
    # refuses the downgrade with the Redis keys untouched, instead
    # of deleting first and discovering the loss after.
    from capitalguard.infrastructure.telegram_persistence import (
        dump_persistence)
    engine = create_engine(f"sqlite:///{tmp_path}/mig-binary.db")
    mig = _migration_module()
    _run_migration(engine, mig.upgrade)
    with engine.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO telegram_persistence_entries"
            " (namespace, entry_key, payload) VALUES"
            " ('__backend__', 'selection', :marker)"),
            {"marker": dump_persistence(
                {"backend": "postgresql", "sticky": True,
                 "redis_baseline": "pending"}).decode()})
    fake = _OldReleaseRedis()
    await _seed_baseline(fake)
    fake.hashes["ptb:v2:user_data"][b"99"] = b"\xff\xfe-binary"
    _install_redis(monkeypatch, fake)
    with pytest.raises(RuntimeError, match="not UTF-8"):
        _run_migration(engine, mig.downgrade)
    assert fake.hashes["ptb:v2:user_data"][b"99"] == b"\xff\xfe-binary"
    assert fake.get("ptb:v2:bot_data") is not None
    assert sa.inspect(engine).has_table("telegram_persistence_entries")


# --- Round 4 blocker: atomic delete+tombstone, fenced import merge ---

def _entry_keys(engine):
    with engine.connect() as conn:
        return set(conn.execute(sa.text(
            "SELECT namespace, entry_key"
            " FROM telegram_persistence_entries")).all())


def _commit_fails_from(monkeypatch, call):
    """Context manager failing Session.commit from the nth call on,
    counting calls: call=1 fails the operation's only commit (its
    rollback must be whole); call=2 would fail between the two
    steps if the operation ever regressed to two commits."""
    import contextlib

    from sqlalchemy.orm import Session
    real_commit = Session.commit
    state = {"calls": 0}

    def failing_commit(self):
        state["calls"] += 1
        if state["calls"] >= call:
            raise RuntimeError(f"commit {state['calls']} failed")
        return real_commit(self)

    @contextlib.contextmanager
    def manager():
        monkeypatch.setattr(Session, "commit", failing_commit)
        try:
            yield state
        finally:
            monkeypatch.setattr(Session, "commit", real_commit)

    return manager()


@pytest.mark.asyncio
async def test_remove_commit_failure_never_resurrects_deleted(
        pg, monkeypatch):
    # Failure between the delete and its tombstone must not leave a
    # deleted-without-tombstone entry the baseline import revives:
    # both are one transaction, so a failed removal rolls back whole
    # and a successful one has no second commit to fail between.
    factory, engine = pg
    fake = _OldReleaseRedis()
    await _seed_baseline(fake)
    _redis_down(monkeypatch)
    first, backend = build_startup_persistence(
        redis_url="redis://down/0", session_factory=factory, engine=engine)
    assert backend == "postgresql" and first.baseline_pending() is True
    await first.update_user_data(7, {"state": "postgres-user-7"})

    with _commit_fails_from(monkeypatch, 1):
        with pytest.raises(RuntimeError, match="commit 1 failed"):
            await first.drop_user_data(7)
    # Rolled back together: entry present, no tombstone.
    assert await first.get_user_data() == {7: {"state": "postgres-user-7"}}
    assert ("__tombstone__", "user_data:7") not in _entry_keys(engine)

    # Retry: exactly one commit, so no between-steps failure exists;
    # entry gone and tombstone present together.
    with _commit_fails_from(monkeypatch, 2) as commits:
        await first.drop_user_data(7)
    assert commits["calls"] == 1
    assert await first.get_user_data() == {}
    assert ("__tombstone__", "user_data:7") in _entry_keys(engine)

    # The baseline import honors it: 7 stays deleted, the rest lands.
    _install_redis(monkeypatch, fake)
    second, backend = build_startup_persistence(
        redis_url="redis://back/0", session_factory=factory, engine=engine)
    assert backend == "postgresql" and second.baseline_pending() is False
    assert await second.get_user_data() == {42: {"state": "redis-user-42"}}
    assert await second.get_bot_data() == {"mode": "redis-bot"}


@pytest.mark.asyncio
async def test_import_commit_failure_keeps_tombstone_and_pending(
        pg, monkeypatch):
    # Failure inside the import merge (after inserts, before the
    # marker flip/tombstone clear would have committed separately)
    # rolls the whole merge back: no partial import, baseline still
    # pending, tombstone intact -- and the retry, a single commit
    # with no between-steps failure, still does not resurrect the
    # deleted entry.
    factory, engine = pg
    fake = _OldReleaseRedis()
    await _seed_baseline(fake)
    _redis_down(monkeypatch)
    first, _ = build_startup_persistence(
        redis_url="redis://down/0", session_factory=factory, engine=engine)
    assert first.baseline_pending() is True
    await first.drop_user_data(7)  # Redis-only entry; tombstone only
    assert ("__tombstone__", "user_data:7") in _entry_keys(engine)

    with _commit_fails_from(monkeypatch, 1):
        with pytest.raises(RuntimeError, match="commit 1 failed"):
            first.import_redis_baseline(fake)

    assert await first.get_user_data() == {}  # nothing partially imported
    assert await first.get_bot_data() == {}
    assert first.baseline_pending() is True
    assert ("__tombstone__", "user_data:7") in _entry_keys(engine)

    with _commit_fails_from(monkeypatch, 2) as commits:
        counts = first.import_redis_baseline(fake)
    assert commits["calls"] == 1
    assert counts == {"imported": 5, "kept_postgres": 0,
                      "deleted_in_postgres": 1, "unreadable_skipped": 0}
    assert first.baseline_pending() is False
    assert await first.get_user_data() == {42: {"state": "redis-user-42"}}
    assert await first.get_bot_data() == {"mode": "redis-bot"}
    assert not any(ns == "__tombstone__" for ns, _ in _entry_keys(engine))


@pytest.mark.parametrize("action", ["remove", "update"])
def test_writer_fenced_during_import_never_resurrects_or_clobbers(
        pg, monkeypatch, action):
    # A writer racing the namespace import is fenced until the
    # merge commits, then applies on top of the imported state: a
    # racing deletion deletes the imported row (never resurrected
    # by the merge landing after it) and a racing update overwrites
    # the stale Redis value (never clobbered by it).
    import threading

    from capitalguard.infrastructure import telegram_persistence as tp
    factory, engine = pg
    fake = _OldReleaseRedis()
    asyncio.run(_seed_baseline(fake))
    _redis_down(monkeypatch)
    first, _ = build_startup_persistence(
        redis_url="redis://down/0", session_factory=factory, engine=engine)
    assert first.baseline_pending() is True

    importer = PostgresPersistence(session_factory=factory, engine=engine)
    writer = PostgresPersistence(session_factory=factory, engine=engine)
    entered = threading.Event()
    release = threading.Event()
    target = tp.dump_persistence({"state": "redis-user-7"})
    real_load = tp.load_persistence

    def pausing_load(payload):
        if payload == target and not entered.is_set():
            entered.set()
            release.wait(timeout=10)
        return real_load(payload)

    monkeypatch.setattr(tp, "load_persistence", pausing_load)
    errors = {}

    def run_import():
        try:
            importer.import_redis_baseline(fake)
        except Exception as exc:  # surfaced by assertion below
            errors["import"] = exc

    def run_writer():
        try:
            if action == "remove":
                asyncio.run(writer.drop_user_data(7))
            else:
                asyncio.run(writer.update_user_data(
                    7, {"state": "writer-user-7"}))
        except Exception as exc:  # surfaced by assertion below
            errors["writer"] = exc

    import_thread = threading.Thread(target=run_import)
    import_thread.start()
    assert entered.wait(timeout=5), "import never reached the merge"
    writer_thread = threading.Thread(target=run_writer)
    writer_thread.start()
    writer_thread.join(timeout=0.7)
    assert writer_thread.is_alive(), "writer was not fenced by the import"
    release.set()
    import_thread.join(timeout=5)
    writer_thread.join(timeout=5)
    assert not import_thread.is_alive() and not writer_thread.is_alive()
    assert errors == {}

    assert importer.baseline_pending() is False
    users = asyncio.run(importer.get_user_data())
    if action == "remove":
        assert users == {42: {"state": "redis-user-42"}}
    else:
        assert users == {42: {"state": "redis-user-42"},
                         7: {"state": "writer-user-7"}}
    assert not any(ns == "__tombstone__" for ns, _ in _entry_keys(engine))


# --- Round 5 blocker: marker re-read under the import fence -----------

class _PausingRedis(_OldReleaseRedis):
    """Pauses one named thread inside its first user_data read, after
    capturing the stale snapshot: that boot has read Redis and seen a
    pending baseline, but has not yet reached the import fence --
    exactly the overlap window two simultaneous boots create."""

    def __init__(self, pause_thread):
        super().__init__()
        import threading
        self.pause_thread = pause_thread
        self.entered = threading.Event()
        self.release = threading.Event()
        self._paused_once = False

    def hgetall(self, key):
        import threading
        result = super().hgetall(key)
        if (key == "ptb:v2:user_data" and not self._paused_once
                and threading.current_thread().name == self.pause_thread):
            self._paused_once = True
            self.entered.set()
            self.release.wait(timeout=10)
        return result


def _overlapping_boot_b(factory, engine, fake):
    """Start boot B's import paused mid-Redis-read; return its
    persistence, thread, and result/error holders."""
    import threading
    boot_b = PostgresPersistence(session_factory=factory, engine=engine)
    assert boot_b.baseline_pending() is True
    result, errors = {}, {}

    def run_b():
        try:
            result["counts"] = boot_b.import_redis_baseline(fake)
        except Exception as exc:  # surfaced by assertion below
            errors["boot_b"] = exc

    thread = threading.Thread(target=run_b, name="boot-b")
    thread.start()
    assert fake.entered.wait(timeout=5), "boot B never reached Redis read"
    return boot_b, thread, result, errors


def _finish_boot_b(fake, thread, errors):
    fake.release.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert errors == {}


_ZERO_COUNTS = {"imported": 0, "kept_postgres": 0,
                "deleted_in_postgres": 0, "unreadable_skipped": 0}


def test_overlapping_boots_never_reimport_deleted_row(pg, monkeypatch):
    # Boot B read stale Redis (users 42+7) and saw the baseline
    # pending. Boot A then wins the fence: its import honors the
    # prior tombstone for 7, flips the marker and clears tombstones.
    # User 42 is deleted AFTER A's commit (marker imported, so no
    # tombstone). B must re-read the marker under its fence and exit
    # without merging, or its stale snapshot resurrects both rows.
    factory, engine = pg
    fake = _PausingRedis("boot-b")
    asyncio.run(_seed_baseline(fake))
    _redis_down(monkeypatch)
    first, _ = build_startup_persistence(
        redis_url="redis://down/0", session_factory=factory, engine=engine)
    assert first.baseline_pending() is True
    asyncio.run(first.drop_user_data(7))  # prior tombstone
    assert ("__tombstone__", "user_data:7") in _entry_keys(engine)

    boot_b, thread, result, errors = _overlapping_boot_b(
        factory, engine, fake)
    counts_a = first.import_redis_baseline(fake)
    assert counts_a == {"imported": 5, "kept_postgres": 0,
                        "deleted_in_postgres": 1, "unreadable_skipped": 0}
    asyncio.run(first.drop_user_data(42))  # deletion between commits
    assert not any(ns == "__tombstone__" for ns, _ in _entry_keys(engine))
    _finish_boot_b(fake, thread, errors)

    assert result["counts"] == _ZERO_COUNTS  # exited without merging
    assert boot_b.baseline_pending() is False
    assert asyncio.run(boot_b.get_user_data()) == {}  # 42 and 7 stay gone
    assert asyncio.run(boot_b.get_bot_data()) == {"mode": "redis-bot"}
    assert not any(ns == "__tombstone__" for ns, _ in _entry_keys(engine))


def test_rollback_preservation_win_blocks_overlapping_import(
        pg, monkeypatch):
    # Same overlap, but the rollback preservation wins instead of a
    # second boot: it flips the marker to imported and clears the
    # tombstone in its own committed transaction. A deletion after
    # that commit must not be undone by the overlapping boot's
    # stale Redis snapshot reaching the fence afterwards.
    factory, engine = pg
    fake = _PausingRedis("boot-b")
    asyncio.run(_seed_baseline(fake))
    _redis_down(monkeypatch)
    first, _ = build_startup_persistence(
        redis_url="redis://down/0", session_factory=factory, engine=engine)
    assert first.baseline_pending() is True
    asyncio.run(first.drop_user_data(7))  # prior tombstone

    boot_b, thread, result, errors = _overlapping_boot_b(
        factory, engine, fake)
    mig = _migration_module()
    _install_redis(monkeypatch, fake)
    with engine.connect() as bind:
        mig._preserve_baseline_in_postgres(
            bind, ["telegram_persistence_entries"])
    asyncio.run(first.drop_user_data(42))  # deletion after rollback win
    _finish_boot_b(fake, thread, errors)

    assert result["counts"] == _ZERO_COUNTS  # exited without merging
    assert boot_b.baseline_pending() is False
    assert asyncio.run(boot_b.get_user_data()) == {}
    assert asyncio.run(boot_b.get_bot_data()) == {"mode": "redis-bot"}


def test_import_fence_sets_explicit_lock_timeout(pg):
    # The fence wait is bounded explicitly, before the lock is
    # taken, on both dialects -- never an unbounded startup wait
    # behind another boot's merge.
    assert PostgresPersistence._import_fence_statements(
        "postgresql", "telegram_persistence_entries") == [
            "SET LOCAL lock_timeout = '10s'",
            "LOCK TABLE telegram_persistence_entries"
            " IN SHARE ROW EXCLUSIVE MODE",
        ]
    assert PostgresPersistence._import_fence_statements(
        "sqlite", "telegram_persistence_entries") == [
            "PRAGMA busy_timeout = 10000",
            "BEGIN IMMEDIATE",
        ]
    assert PostgresPersistence._import_fence_statements(
        "mysql", "telegram_persistence_entries") == []
    # SQLite's busy_timeout is connection-scoped: the import
    # restores the pooled connection's previous value (the driver
    # default) instead of leaking its 10s bound into later writers.
    factory, engine = pg
    persistence = PostgresPersistence(session_factory=factory, engine=engine)
    persistence.import_redis_baseline(_OldReleaseRedis())
    with engine.connect() as conn:
        assert conn.execute(sa.text("PRAGMA busy_timeout")).scalar() == 5000
