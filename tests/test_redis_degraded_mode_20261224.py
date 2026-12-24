"""Redis outage degraded mode (2026-12-24): external Redis stopped and
Core refused to start (/ready 502). Redis uses in Core are PTB
persistence, the price-cache L2, and symbol-event Pub/Sub -- all inside
the single Core process. Degraded mode must be announced (/ready red
naming redis=degraded, /health up), never silent, and must recover
automatically when Redis returns.
"""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest
import redis as redis_lib
from fastapi.testclient import TestClient

from capitalguard.infrastructure import symbol_events
from capitalguard.interfaces.api import main as api_main
from capitalguard.interfaces.api.main import (
    MemoryPersistence, RedisPersistence, ResilientPersistence, app,
    build_startup_persistence,
)


class FakeRedis:
    """In-memory stand-in with the sync client surface RedisPersistence uses."""

    def __init__(self, fail=False):
        self.h = {}
        self.kv = {}
        self.fail = fail

    def _check(self):
        if self.fail:
            raise redis_lib.ConnectionError("down")

    def ping(self):
        self._check()
        return True

    def get(self, k):
        self._check()
        return self.kv.get(k)

    def set(self, k, v):
        self._check()
        self.kv[k] = v

    def delete(self, k):
        self._check()
        self.kv.pop(k, None)
        self.h.pop(k, None)

    def hset(self, n, k, v):
        self._check()
        self.h.setdefault(n, {})[k] = v

    def hget(self, n, k):
        self._check()
        return self.h.get(n, {}).get(k)

    def hgetall(self, n):
        self._check()
        return dict(self.h.get(n, {}))

    def hdel(self, n, k):
        self._check()
        self.h.get(n, {}).pop(k, None)


# --- startup selection -------------------------------------------------------

def test_startup_without_redis_url_is_degraded_memory_not_death(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    p = build_startup_persistence()
    assert p.status == "degraded" and p.backend_name == "memory"


def test_startup_with_dead_redis_is_degraded_memory_not_death(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:63999/0")
    p = build_startup_persistence()
    assert p.status == "degraded" and p.backend_name == "memory"


def test_startup_with_healthy_redis_uses_redis(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://example.invalid/0")
    monkeypatch.setattr(api_main, "_redis_client", lambda url: FakeRedis())
    p = build_startup_persistence()
    assert p.status == "ok" and p.backend_name == "redis"


# --- memory persistence semantics ---------------------------------------------

@pytest.mark.asyncio
async def test_memory_persistence_roundtrip_and_isolation():
    p = MemoryPersistence()
    await p.update_user_data(7, {"draft": {"targets": {(1, 2): "x"}}, "n": 1})
    got = await p.get_user_data()
    assert got == {7: {"draft": {"targets": {(1, 2): "x"}}, "n": 1}}
    got[7]["n"] = 99
    assert (await p.get_user_data())[7]["n"] == 1  # stored copy isolated
    await p.update_conversation("creation", (10, 7), 3)
    assert await p.get_conversations("creation") == {(10, 7): 3}
    await p.clear_conversations()
    assert await p.get_conversations("creation") == {}
    await p.drop_user_data(7)
    assert await p.get_user_data() == {}


# --- mid-run death and automatic recovery --------------------------------------

@pytest.mark.asyncio
async def test_redis_dying_mid_run_degrades_and_recovers_with_merge(monkeypatch):
    fake = FakeRedis()
    p = ResilientPersistence("redis://example.invalid/0", RedisPersistence(fake))
    await p.update_user_data(1, {"a": 1})
    assert p.status == "ok"

    fake.fail = True  # Redis dies mid-run: no raise into PTB handling
    await p.update_user_data(2, {"b": 2})
    assert p.status == "degraded" and p.backend_name == "memory"
    assert await p.get_user_data() == {2: {"b": 2}}  # unreachable data not claimed

    recovered = FakeRedis()
    recovered.h = fake.h  # same stored data returns with the server
    monkeypatch.setattr(api_main, "_redis_client", lambda url: recovered)
    assert p._try_reconnect() is True
    assert p.status == "ok" and p.backend_name == "redis"
    # memory entry merged in, pre-outage Redis entry preserved
    assert await p.get_user_data() == {1: {"a": 1}, 2: {"b": 2}}


@pytest.mark.asyncio
async def test_reconnect_failure_stays_degraded(monkeypatch):
    p = ResilientPersistence("redis://example.invalid/0", MemoryPersistence())
    monkeypatch.setattr(api_main, "_redis_client", lambda url: FakeRedis(fail=True))
    assert p._try_reconnect() is False
    assert p.status == "degraded"


# --- /ready naming --------------------------------------------------------------

@pytest.fixture
def ready_state(monkeypatch):
    alert = NS(is_running=lambda: True, last_tick_age_seconds=lambda: 0.1,
               degraded_symbols=list, symbol_tick_ages=lambda: {"BTCUSDT:Futures": 0.1},
               active_trigger_count=lambda *_: 0,
               scalar_spot_trigger_count=lambda: 0,
               other_spot_trigger_count=lambda: 0)
    saved = {attr: getattr(app.state, attr, None) for attr in
             ("ready", "runtime_status", "ptb_app", "degraded_tasks", "services", "redis_persistence")}
    for attr, value in {"ready": True, "runtime_status": "ready", "ptb_app": object(),
                        "degraded_tasks": set(), "services": {"alert_service": alert}}.items():
        setattr(app.state, attr, value)
    monkeypatch.setattr(api_main, "_stuck_receipt_count", lambda: 0)
    monkeypatch.setitem(api_main._AI_SERVICE_CACHE, "status", "ok")
    monkeypatch.setitem(api_main._AI_SERVICE_CACHE, "at", 1e18)
    yield
    for attr, value in saved.items():
        setattr(app.state, attr, value)


def test_ready_red_and_names_redis_degraded_health_stays_up(ready_state, monkeypatch):
    app.state.redis_persistence = ResilientPersistence(None, MemoryPersistence())
    r = TestClient(app).get("/ready")
    assert r.status_code == 503
    assert r.json()["detail"]["redis"] == "degraded"
    assert r.json()["detail"]["status"] == "not_ready"
    ready, detail = api_main._readiness_detail()
    assert ready is False
    assert detail["checks"]["redis_status"] == "degraded"
    assert detail["checks"]["persistence_backend"] == "memory"
    h = TestClient(app).get("/health")
    assert h.status_code == 200 and h.json()["status"] == "ok"


def test_ready_ok_names_redis_ok(ready_state, monkeypatch):
    app.state.redis_persistence = ResilientPersistence(
        "redis://x/0", RedisPersistence(FakeRedis()))
    r = TestClient(app).get("/ready")
    assert r.status_code == 200
    assert r.json()["redis"] == "ok" and r.json()["status"] == "ok"


# --- symbol events: in-process primary, required semantics ---------------------

@pytest.mark.asyncio
async def test_required_symbol_event_delivered_in_process_without_redis(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    queue = asyncio.Queue(maxsize=10)
    listener_id = symbol_events.register_symbol_listener(queue)
    try:
        await symbol_events.publish_symbol_event("btcusdt", "Futures", required=True)
        event = await asyncio.wait_for(queue.get(), timeout=1)
        assert event == {"action": "ADD", "symbol": "BTCUSDT", "market": "Futures"}
    finally:
        symbol_events.unregister_symbol_listener(listener_id)


@pytest.mark.asyncio
async def test_required_symbol_event_without_any_listener_still_raises(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    with pytest.raises(RuntimeError):
        await symbol_events.publish_symbol_event("BTCUSDT", "Futures", required=True)
    # non-required never raises into creation
    await symbol_events.publish_symbol_event("BTCUSDT", "Futures", required=False)


@pytest.mark.asyncio
async def test_streamer_handles_inprocess_event():
    from capitalguard.infrastructure.sched.price_streamer import PriceStreamer
    streamer = PriceStreamer(asyncio.Queue(), MagicMock())
    streamer.client = MagicMock()
    streamer.client.update_subscriptions = AsyncMock()
    await streamer._handle_symbol_event(
        {"action": "ADD", "symbol": "ETHUSDT", "market": "Futures"})
    streamer.client.update_subscriptions.assert_awaited_once_with(["ETHUSDT"])
    assert streamer._subscribed_symbols == {"ETHUSDT"}


# --- price cache L2 cooldown ------------------------------------------------------

@pytest.mark.asyncio
async def test_price_cache_l2_failure_cools_down_and_l1_serves(monkeypatch):
    from capitalguard.infrastructure.price_cache import AdvancedCacheSystem
    cache = AdvancedCacheSystem(redis_url="redis://example.invalid/0")
    failing = MagicMock()
    failing.setex = AsyncMock(side_effect=ConnectionError("down"))
    monkeypatch.setattr(cache, "_get_redis", lambda: failing if cache._l2_down_until == 0 else None)
    await cache.set("k", {"price": 1}, ttl=60)
    assert cache._l2_down_until > 0
    assert await cache.get("k") == {"price": 1}
