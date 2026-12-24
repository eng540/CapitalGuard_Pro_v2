"""2026-12-24: external Redis stopped (ConnectionReset), Core refused to
start and /ready was 502. Acceptance: startup persistence selection
never refuses over Redis alone; PostgreSQL persistence saves/restores
across a rebuild with the same semantics; price cache and symbol
pub/sub paths do not collapse without Redis, and the required native
symbol handoff is proven by the in-process streamer listener.
"""
import asyncio
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.config import settings
from capitalguard.infrastructure.telegram_persistence import (
    PostgresPersistence,
    build_startup_persistence,
)


@pytest.fixture()
def pg(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/persistence.db")
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    return factory, engine


@pytest.mark.asyncio
async def test_postgres_persistence_roundtrip_across_rebuild(pg):
    factory, engine = pg
    first = PostgresPersistence(session_factory=factory, engine=engine)
    await first.update_bot_data({"mode": "live", "limit": Decimal("1.5")})
    await first.update_user_data(42, {"draft": {"targets": [Decimal("10"), Decimal("20")]}})
    await first.update_chat_data(-100, {"pinned": True})
    await first.update_callback_data({(1, 2): "x"})
    await first.update_conversation("creation", (7, 42), 3)

    rebuilt = PostgresPersistence(session_factory=factory, engine=engine)
    assert await rebuilt.get_bot_data() == {"mode": "live", "limit": Decimal("1.5")}
    assert await rebuilt.get_user_data() == {42: {"draft": {"targets": [Decimal("10"), Decimal("20")]}}}
    assert await rebuilt.get_chat_data() == {-100: {"pinned": True}}
    assert await rebuilt.get_callback_data() == {(1, 2): "x"}
    assert await rebuilt.get_conversations("creation") == {(7, 42): 3}

    # Startup policy unchanged: conversations cleared, the rest kept.
    await rebuilt.clear_conversations()
    assert await rebuilt.get_conversations("creation") == {}
    assert await rebuilt.get_user_data() != {}

    await rebuilt.drop_user_data(42)
    await rebuilt.drop_chat_data(-100)
    await rebuilt.update_callback_data(None)
    assert await rebuilt.get_user_data() == {}
    assert await rebuilt.get_chat_data() == {}
    assert await rebuilt.get_callback_data() is None


@pytest.mark.asyncio
async def test_postgres_persistence_privacy_empty_drop_and_refresh(pg, monkeypatch):
    factory, engine = pg
    store = PostgresPersistence(session_factory=factory, engine=engine)
    monkeypatch.setattr(settings, "TELEGRAM_PRIVACY_NOTICE_ENABLED", True)
    await store.update_user_data(9, {"state": "x"})
    await store.update_user_data(9, {})
    assert await store.get_user_data() == {}
    await store.update_chat_data(9, {})
    assert await store.get_chat_data() == {}

    monkeypatch.setattr(settings, "TELEGRAM_PRIVACY_NOTICE_ENABLED", False)
    await store.update_user_data(9, {"state": "y"})
    target = {}
    await store.refresh_user_data(9, target)
    assert target == {"state": "y"}


def test_startup_selection_without_redis_url_uses_postgres(pg):
    factory, engine = pg
    persistence, backend = build_startup_persistence(
        redis_url="", session_factory=factory, engine=engine)
    assert backend == "postgresql"
    assert isinstance(persistence, PostgresPersistence)


def test_startup_selection_dead_redis_falls_back_to_postgres(pg):
    factory, engine = pg
    # Nothing listens on 127.0.0.1:6399: connection refused, like the
    # stopped external Redis. Startup must not raise.
    persistence, backend = build_startup_persistence(
        redis_url="redis://127.0.0.1:6399/0",
        session_factory=factory, engine=engine)
    assert backend == "postgresql"
    assert isinstance(persistence, PostgresPersistence)


@pytest.mark.asyncio
async def test_price_cache_without_redis_serves_l1(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    from capitalguard.infrastructure.price_cache import AdvancedCacheSystem
    cache = AdvancedCacheSystem()
    await cache.set("price:FUTURES:BTCUSDT", 100.0, ttl=10)
    assert await cache.get("price:FUTURES:BTCUSDT") == 100.0
    await cache.delete("price:FUTURES:BTCUSDT")
    assert await cache.get("price:FUTURES:BTCUSDT") is None


@pytest.mark.asyncio
async def test_price_cache_dead_redis_pauses_l2_and_serves_l1():
    from capitalguard.infrastructure.price_cache import AdvancedCacheSystem
    cache = AdvancedCacheSystem(redis_url="redis://127.0.0.1:6399/0")
    await cache.set("k", "v", ttl=10)  # L2 attempt fails, must not raise
    assert cache._redis_down_until > 0
    assert await cache.get("k") == "v"  # L1, no second dead-Redis attempt


@pytest.mark.asyncio
async def test_required_symbol_event_proven_by_inprocess_listener(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    from capitalguard.application.services.creation_service import _publish_symbol_event
    from capitalguard.infrastructure.sched import symbol_events

    received = []

    async def handler(action, symbol, market):
        received.append((action, symbol, market))
        return True  # explicit acknowledgement; silence is not success

    symbol_events.register(asyncio.get_running_loop(), handler)
    try:
        await _publish_symbol_event("BTCUSDT", "Futures", required=True)
        await asyncio.sleep(0.05)
    finally:
        symbol_events.unregister(handler)
    assert received == [("ADD", "BTCUSDT", "Futures")]


@pytest.mark.asyncio
async def test_required_symbol_event_without_any_listener_still_raises(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    from capitalguard.application.services.creation_service import _publish_symbol_event
    from capitalguard.infrastructure.sched import symbol_events
    assert symbol_events.listener_count() == 0
    with pytest.raises(RuntimeError):
        await _publish_symbol_event("BTCUSDT", "Futures", required=True)
    # Non-required stays fire-and-forget.
    await _publish_symbol_event("BTCUSDT", "Futures")


@pytest.mark.asyncio
async def test_streamer_handles_inprocess_symbol_event():
    from unittest.mock import AsyncMock, MagicMock
    from capitalguard.infrastructure.sched.price_streamer import PriceStreamer

    streamer = PriceStreamer.__new__(PriceStreamer)
    streamer._running = True
    streamer.spot_client = None
    streamer._subscribed_symbols = set()
    streamer.client = MagicMock()
    streamer.client.update_subscriptions = AsyncMock(return_value=True)
    await streamer._handle_symbol_event("ADD", "ethusdt", "Futures")
    assert streamer._subscribed_symbols == {"ETHUSDT"}
    streamer.client.update_subscriptions.assert_awaited_once_with(["ETHUSDT"], wait_ack=True)
