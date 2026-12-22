"""One source venue governs the price read and cache write."""
from unittest.mock import AsyncMock

from tests.test_feed_provenance import PriceService, _FakeCache, pytestmark  # noqa: F401


async def test_legacy_missing_market_does_not_store_spot_rest_in_futures_cache(monkeypatch):
    fake = _FakeCache()
    monkeypatch.setattr('capitalguard.infrastructure.price_cache.core_cache', fake)
    rest = AsyncMock(side_effect=lambda _symbol, is_spot: 88.0 if is_spot else 104.0)
    monkeypatch.setattr('capitalguard.application.services.price_service.BinancePricing.get_price', rest)
    price = await PriceService().get_cached_price('BTCUSDT', None, force_refresh=True, allow_coingecko=False)
    assert price == 104.0
    rest.assert_awaited_once_with('BTCUSDT', False)
    assert fake.set_calls == [('price:FUTURES:BTCUSDT', 104.0, 10)]


async def test_unrecognized_venue_does_not_use_or_label_any_exchange_quote(monkeypatch):
    fake = _FakeCache({'price:FUTURES:BTCUSDT': 104.0})
    monkeypatch.setattr('capitalguard.infrastructure.price_cache.core_cache', fake)
    rest = AsyncMock(return_value=104.0)
    monkeypatch.setattr('capitalguard.application.services.price_service.BinancePricing.get_price', rest)
    assert await PriceService().get_cached_price('BTCUSDT', 'Unknown venue') is None
    assert await PriceService().get_cached_price('BTCUSDT', 'Unknown venue', force_refresh=True) is None
    assert fake.set_calls == []
    rest.assert_not_awaited()
