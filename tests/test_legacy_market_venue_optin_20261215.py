"""Private ASGI proof only, no application startup or network."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import httpx
import pytest
from fastapi import FastAPI

from capitalguard.interfaces.api.routers.webapp import router


@pytest.fixture
def app():
    isolated = FastAPI()
    isolated.include_router(router)
    isolated.state.services = {}
    return isolated


@pytest.mark.asyncio
async def test_optional_form_endpoint_does_not_change_legacy_price_response(monkeypatch, app):
    lookup = AsyncMock(side_effect=[88.0, None, 104.0])
    monkeypatch.setattr(app.state, 'services', {'price_service': SimpleNamespace(get_cached_price=lookup)})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://synthetic.invalid') as client:
        assert (await client.get('/api/webapp/price?symbol=BTCUSDT')).json() == {'price': 88.0}
        no_quote = await client.get('/api/webapp/price?quote_scope=venue&symbol=BTCUSDT&market=Futures')
        assert no_quote.json() == {'symbol':'BTCUSDT', 'market':'Futures', 'source':'venue_only',
                                  'status':'unavailable', 'price':None}
        spot = await client.get('/api/webapp/price?quote_scope=venue&symbol=BTCUSDT&market=Spot')
        assert spot.json() == {'symbol':'BTCUSDT', 'market':'Spot', 'source':'venue_only',
                               'status':'available', 'price':104.0}
        bad_market = await client.get('/api/webapp/price?quote_scope=venue&symbol=BTCUSDT&market=Unknown')
        no_market = await client.get('/api/webapp/price?quote_scope=venue&symbol=BTCUSDT')
        assert bad_market.status_code == no_market.status_code == 422
    assert lookup.await_args_list == [call('BTCUSDT','Futures',False),
                                      call('BTCUSDT','Futures',allow_coingecko=False),
                                      call('BTCUSDT','Spot',allow_coingecko=False)]


@pytest.mark.asyncio
@pytest.mark.parametrize('only_venue,mkt,expected_rest,expected_aggregate', [
    (False, 'Futures', 1, 1), (True, 'Futures', 1, 0), (True, 'Spot', 1, 0),
])
async def test_real_price_service_does_not_add_retry_loop_during_sequential_outage(
        monkeypatch, app, only_venue, mkt, expected_rest, expected_aggregate):
    from capitalguard.application.services import price_service as prices

    monkeypatch.setenv('MARKET_DATA_PROVIDER','binance')
    monkeypatch.setattr(prices, 'price_cache', prices.InMemoryCache(ttl_seconds=10))
    monkeypatch.setattr('capitalguard.infrastructure.core_engine.core_cache', SimpleNamespace(get=AsyncMock(return_value=None)))
    rest = AsyncMock(return_value=None)
    aggregate = AsyncMock(return_value=88.0)
    monkeypatch.setattr(prices.BinancePricing, 'get_price', rest)
    monkeypatch.setattr(prices, 'CoinGeckoClient', lambda: SimpleNamespace(get_price=aggregate))
    monkeypatch.setattr(app.state, 'services', {'price_service':prices.PriceService()})
    url = '/api/webapp/price?symbol=BTCUSDT' + (f'&market={mkt}&quote_scope=venue' if only_venue else '')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://synthetic.invalid') as client:
        for _ in range(6):
            response = await client.get(url)
            assert response.status_code == 200
            assert response.json()['price'] == (None if only_venue else 88.0)
    assert rest.await_count == expected_rest and aggregate.await_count == expected_aggregate
    rest.assert_awaited_once_with('BTCUSDT', mkt == 'Spot')
