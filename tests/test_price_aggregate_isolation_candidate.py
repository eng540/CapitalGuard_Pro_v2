"""Cache-only provenance boundaries using synthetic input, no providers or Redis."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services import price_service as prices
from capitalguard.interfaces.api.routers.webapp import get_price
from tests.test_feed_provenance import _FakeCache

pytestmark = pytest.mark.asyncio


async def test_display_aggregate_cannot_seed_a_venue_only_read(monkeypatch):
    monkeypatch.setenv('MARKET_DATA_PROVIDER', 'binance')
    monkeypatch.setattr(prices, 'price_cache', prices.InMemoryCache(ttl_seconds=10))
    venue_cache = _FakeCache()
    monkeypatch.setattr('capitalguard.infrastructure.core_engine.core_cache', venue_cache)
    rest = AsyncMock(side_effect=[None, 104.0])
    monkeypatch.setattr(prices.BinancePricing, 'get_price', rest)
    aggregate = AsyncMock(return_value=88.0)
    monkeypatch.setattr(prices, 'CoinGeckoClient', lambda: SimpleNamespace(get_price=aggregate))
    service = prices.PriceService()
    assert await service.get_cached_price('BTCUSDT', 'Futures', allow_coingecko=True) == 88.0
    assert venue_cache.set_calls == []
    assert await service.get_cached_price('BTCUSDT', 'Futures', allow_coingecko=False) is None
    assert await service.get_cached_price('BTCUSDT', 'Futures', force_refresh=True, allow_coingecko=False) == 104.0
    aggregate.assert_awaited_once_with('BTCUSDT')
    assert venue_cache.set_calls == [('price:FUTURES:BTCUSDT', 104.0, 10)]


async def test_explicit_futures_web_quote_never_requests_aggregate():
    get = AsyncMock(return_value=None)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(services={
        'price_service': SimpleNamespace(get_cached_price=get),
    })))
    await get_price('btcusdt', request)
    get.assert_awaited_once_with('BTCUSDT', 'Futures', False, allow_coingecko=False)


async def test_allowed_aggregate_remains_display_fallback_only(monkeypatch):
    monkeypatch.setenv('MARKET_DATA_PROVIDER', 'binance')
    monkeypatch.setattr(prices, 'price_cache', prices.InMemoryCache(ttl_seconds=10))
    venue_cache = _FakeCache()
    monkeypatch.setattr('capitalguard.infrastructure.core_engine.core_cache', venue_cache)
    monkeypatch.setattr(prices.BinancePricing, 'get_price', AsyncMock(return_value=None))
    mock = AsyncMock(return_value=88.0)
    monkeypatch.setattr(prices, 'CoinGeckoClient', lambda: SimpleNamespace(get_price=mock))
    service = prices.PriceService()
    assert await service.get_cached_price('BTCUSDT', 'Futures', allow_coingecko=True) == 88.0
    assert await service.get_cached_price('BTCUSDT', 'Spot', allow_coingecko=True) == 88.0
    assert await service.get_cached_price('BTCUSDT', 'Futures', allow_coingecko=False) is None
    assert await service.get_cached_price('BTCUSDT', 'Spot', allow_coingecko=False) is None
    mock.assert_awaited_once_with('BTCUSDT')
    assert venue_cache.set_calls == []


async def test_cached_outage_does_not_repeat_providers_and_venue_cache_preempts(monkeypatch):
    monkeypatch.setenv('MARKET_DATA_PROVIDER', 'binance')
    monkeypatch.setattr(prices, 'price_cache', prices.InMemoryCache(ttl_seconds=10))
    venue_cache = _FakeCache()
    monkeypatch.setattr('capitalguard.infrastructure.core_engine.core_cache', venue_cache)
    rest = AsyncMock(return_value=None)
    aggregate = AsyncMock(return_value=88.0)
    monkeypatch.setattr(prices.BinancePricing, 'get_price', rest)
    monkeypatch.setattr(prices, 'CoinGeckoClient', lambda: SimpleNamespace(get_price=aggregate))
    service = prices.PriceService()
    for _ in range(4):
        assert await service.get_cached_price('BTCUSDT', 'Futures', allow_coingecko=True) == 88.0
    rest.assert_awaited_once_with('BTCUSDT', False)
    aggregate.assert_awaited_once_with('BTCUSDT')
    for _ in range(4):
        assert await service.get_cached_price('BTCUSDT', 'Futures', allow_coingecko=False) is None
    rest.assert_awaited_once_with('BTCUSDT', False)
    aggregate.assert_awaited_once_with('BTCUSDT')
    venue_cache.values['price:FUTURES:BTCUSDT'] = 104.0
    assert await service.get_cached_price('BTCUSDT', 'Futures', allow_coingecko=True) == 104.0
    rest.assert_awaited_once_with('BTCUSDT', False)
    aggregate.assert_awaited_once_with('BTCUSDT')


async def test_venue_only_route_bounds_misses_but_force_bypasses(monkeypatch):
    monkeypatch.setenv('MARKET_DATA_PROVIDER', 'binance')
    monkeypatch.setattr(prices, 'price_cache', prices.InMemoryCache(ttl_seconds=10))
    monkeypatch.setattr('capitalguard.infrastructure.core_engine.core_cache', _FakeCache())
    rest = AsyncMock(side_effect=[None, 104.0])
    aggregate = AsyncMock(side_effect=AssertionError('venue-only must not ask aggregate'))
    monkeypatch.setattr(prices.BinancePricing, 'get_price', rest)
    monkeypatch.setattr(prices, 'CoinGeckoClient', lambda: SimpleNamespace(get_price=aggregate))
    service = prices.PriceService()
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(services={'price_service': service})))
    for _ in range(4):
        assert await get_price('btcusdt', request) == {'price': 0.0}
    rest.assert_awaited_once_with('BTCUSDT', False)
    assert await service.get_cached_price('BTCUSDT', 'Futures', force_refresh=True, allow_coingecko=False) == 104.0
    assert rest.await_count == 2
    assert await get_price('btcusdt', request) == {'price': 104.0}
    aggregate.assert_not_awaited()


async def test_venue_rest_miss_expires_on_existing_ten_second_budget(monkeypatch):
    from capitalguard.infrastructure import cache as cache_module

    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(cache_module, 'time', SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setenv('MARKET_DATA_PROVIDER', 'binance')
    monkeypatch.setattr(prices, 'price_cache', prices.InMemoryCache(ttl_seconds=10))
    monkeypatch.setattr('capitalguard.infrastructure.core_engine.core_cache', _FakeCache())
    rest = AsyncMock(side_effect=[None, 104.0])
    monkeypatch.setattr(prices.BinancePricing, 'get_price', rest)
    service = prices.PriceService()
    assert await service.get_cached_price('BTCUSDT', 'Futures', allow_coingecko=False) is None
    clock.now += 9.0
    assert await service.get_cached_price('BTCUSDT', 'Futures', allow_coingecko=False) is None
    rest.assert_awaited_once_with('BTCUSDT', False)
    clock.now += 1.1
    assert await service.get_cached_price('BTCUSDT', 'Futures', allow_coingecko=False) == 104.0
    assert rest.await_count == 2


async def test_racing_venue_miss_cannot_overwrite_a_venue_price(monkeypatch):
    import asyncio

    monkeypatch.setenv('MARKET_DATA_PROVIDER', 'binance')
    monkeypatch.setattr(prices, 'price_cache', prices.InMemoryCache(ttl_seconds=10))
    monkeypatch.setattr('capitalguard.infrastructure.core_engine.core_cache', _FakeCache())
    started, finish = asyncio.Event(), asyncio.Event()
    calls = 0

    async def rest(*_):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await finish.wait()
            return None
        return 104.0

    monkeypatch.setattr(prices.BinancePricing, 'get_price', rest)
    service = prices.PriceService()
    miss = asyncio.create_task(service.get_cached_price('BTCUSDT', 'Futures', allow_coingecko=False))
    await asyncio.wait_for(started.wait(), timeout=1)
    assert await service.get_cached_price('BTCUSDT', 'Futures', allow_coingecko=False) == 104.0
    finish.set()
    assert await miss is None
    assert prices.price_cache.get(service._l0_key('BTCUSDT', 'Futures')) == 104.0
