"""Offline wire fixtures against real catalog, price and WS normalization owners."""

import asyncio
import json
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest

from capitalguard.application.services.market_data_service import MarketDataService
from capitalguard.infrastructure.market.ws_client import BinanceSpotWSClient, BinanceWSClient
from capitalguard.infrastructure.pricing.binance import BinancePricing
from capitalguard.infrastructure.sched.price_streamer import PriceStreamer


# Original synthetic wire fixture, inline so this draft adds only one test file.
_WIRE_JSON = r'''{
  "provenance": "Synthetic, minimized public wire-format examples for deterministic local regression. Not a capture or live availability check.",
  "exchangeInfo": {
    "api.binance.com/api/v3/exchangeInfo": {"symbols": [{"symbol":"BTCUSDT","status":"TRADING"},{"symbol":"ETHUSDT","status":"TRADING"},{"symbol":"LTCUSDT","status":"BREAK"}]},
    "fapi.binance.com/fapi/v1/exchangeInfo": {"symbols": [{"symbol":"BTCUSDT","status":"TRADING"},{"symbol":"SOLUSDT","status":"TRADING"},{"symbol":"ETHUSDT","status":"SETTLING"}]},
    "dapi.binance.com/dapi/v1/exchangeInfo": {"symbols": [{"symbol":"BTCUSD_PERP","status":"TRADING"}]}
  },
  "refresh": {
    "api.binance.com/api/v3/exchangeInfo": {"symbols": [{"symbol":"BTCUSDT","status":"TRADING"},{"symbol":"ETHUSDT","status":"BREAK"}]},
    "fapi.binance.com/fapi/v1/exchangeInfo": {"symbols": []}
  },
  "spot_ticker": {"symbol":"BTCUSDT","price":"101.0100"},
  "futures_ticker": {"symbol":"BTCUSDT","price":"103.0200","time":1797552000123},
  "spot_rest": [{"a":11,"p":"102.0200","q":"0.100","f":311,"l":312,"T":1797552000200,"m":false}],
  "ws_live": {"e":"aggTrade","E":1797552000100,"s":"BTCUSDT","a":10,"p":"101.0100","q":"0.100","f":310,"l":310,"T":1797552000100,"m":true},
  "ws_gap": {"e":"aggTrade","E":1797552000300,"s":"BTCUSDT","a":12,"p":"103.0300","q":"0.200","f":313,"l":314,"T":1797552000300,"m":false},
  "ws_invalid": {"e":"aggTrade","s":"BTCUSDT","a":13,"p":"0.0000","T":1797552000400},
  "ws_after": {"e":"aggTrade","E":1797552000500,"s":"BTCUSDT","a":13,"p":"104.0400","q":"0.300","f":315,"l":317,"T":1797552000500,"m":false}
}
'''

@pytest.fixture
def wire():
    return json.loads(_WIRE_JSON)


@pytest.mark.asyncio
async def test_exchange_info_exact_market_unknown_and_refresh(monkeypatch, wire):
    client_class = httpx.AsyncClient
    responses = wire['exchangeInfo'].copy()
    requests = []

    def handler(request):
        key = request.url.host + request.url.path
        requests.append(key)
        return httpx.Response(200, json=responses[key])

    monkeypatch.setattr(httpx, 'AsyncClient', lambda: client_class(transport=httpx.MockTransport(handler)))
    monkeypatch.setenv('MARKET_DATA_PROVIDER', 'binance')
    service = MarketDataService()
    status = service.trading_symbol_status
    assert status(venue='binance', market='SPOT', symbol='BTCUSDT') is None
    await service.refresh_symbols_cache()
    assert sorted(requests) == sorted(responses)
    checks = [
        ('binance', 'SPOT', ' btcusdt ', True), ('binance', 'SPOT', 'ETHUSDT', True),
        ('binance', 'SPOT', 'LTCUSDT', False), ('binance', 'SPOT', 'SOLUSDT', False),
        ('binance', 'FUTURES', 'SOLUSDT', True), ('binance', 'FUTURES', 'ETHUSDT', False),
        ('binance', 'FUTURES-COIN-M', 'BTCUSD_PERP', True),
        ('binance', 'SPOT', 'UNKNOWNUSDT', False), ('other', 'SPOT', 'BTCUSDT', None),
    ]
    for venue, market, symbol, expected in checks:
        assert status(venue=venue, market=market, symbol=symbol) is expected

    responses.update(wire['refresh'])
    requests.clear()
    await service.refresh_symbols_cache()
    assert sorted(requests) == sorted(responses)
    assert status(venue='binance', market='SPOT', symbol='ETHUSDT') is False
    assert status(venue='binance', market='FUTURES', symbol='SOLUSDT') is True


@pytest.mark.asyncio
async def test_prices_keep_market_time_and_precision_separate(monkeypatch, wire):
    routes = {
        ('api.binance.com', '/api/v3/ticker/price'): wire['spot_ticker'],
        ('fapi.binance.com', '/fapi/v1/ticker/price'): wire['futures_ticker'],
        ('api.binance.com', '/api/v3/aggTrades'): wire['spot_rest'],
    }
    requests = []
    blocked = set()

    def handler(request):
        route = request.url.host, request.url.path
        requests.append(route)
        expected = {'symbol': 'BTCUSDT'}
        if route[1] == '/api/v3/aggTrades':
            expected['limit'] = '1'
        assert dict(request.url.params) == expected
        if route in blocked:
            return httpx.Response(451, json={})
        return httpx.Response(200, json=routes[route])

    spot_ticker, futures_ticker, spot_print = routes
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(BinancePricing, '_client', client)
        assert await BinancePricing.get_price('btcusdt', True) == 101.01
        assert await BinancePricing.get_price('btcusdt', False) == 103.02
        futures = await BinancePricing.get_timed_futures_price('btcusdt')
        spot = await BinancePricing.get_timed_spot_price('btcusdt')
        display = await BinancePricing.get_spot_display_price('btcusdt')
        assert (futures.symbol, futures.market, futures.source, futures.price.as_tuple(), futures.observed_at) == (
            'BTCUSDT', 'Futures', 'BINANCE_REST', Decimal('103.0200').as_tuple(),
            datetime(2026, 12, 18, 0, 0, 0, 123000, tzinfo=timezone.utc),
        )
        assert (spot.symbol, spot.market, spot.source, spot.price.as_tuple(), spot.observed_at) == (
            'BTCUSDT', 'Spot', 'BINANCE_SPOT_AGGTRADE', Decimal('102.0200').as_tuple(),
            datetime(2026, 12, 18, 0, 0, 0, 200000, tzinfo=timezone.utc),
        )
        assert (display.symbol, display.price.as_tuple()) == ('BTCUSDT', Decimal('101.0100').as_tuple())
        assert requests == [spot_ticker, futures_ticker, futures_ticker, spot_print, spot_ticker]
        blocked.add(futures_ticker)
        requests.clear()
        assert await BinancePricing.get_timed_futures_price('BTCUSDT') is None
        assert requests == [futures_ticker]  # no Spot or third-party fallback


@pytest.mark.asyncio
@pytest.mark.parametrize('market,client_type', [('Spot', BinanceSpotWSClient), ('Futures', BinanceWSClient)])
async def test_stream_wire_sequence_duplicate_recovery_and_market(wire, market, client_type):
    rest = AsyncMock(return_value=wire['spot_rest'])
    client = client_type(rest_get=rest)
    seen = []

    async def capture(payload):
        seen.append(payload)

    client.handler = capture
    try:
        first = client._parse_agg_trade(wire['ws_live'])
        await client._route_tick(first)
        await client._route_tick(first)
        assert client._parse_agg_trade(wire['ws_invalid']) is None
        await client._route_tick(client._parse_agg_trade(wire['ws_gap']))
        await asyncio.wait_for(asyncio.gather(*client._backfill_tasks), timeout=2)
        await client._route_tick(client._parse_agg_trade(wire['ws_after']))
        rest.assert_awaited_once()
        assert rest.await_args.args[:2] == ('BTCUSDT', 11)
        assert [p.get('control', p.get('agg_id')) for p in seen] == [10, 'resync_start', 11, 12, 'resync_done', 13]
        assert not client.is_degraded('BTCUSDT')
        ticks = [p for p in seen if 'agg_id' in p]
        assert [(p['price'], p['venue_ts'], p['replay']) for p in ticks] == [
            (101.01, 1797552000100, False), (102.02, 1797552000200, True),
            (103.03, 1797552000300, True), (104.04, 1797552000500, False),
        ]
        assert all(p.get('market') == ('Spot' if market == 'Spot' else None) for p in seen)
        queue = asyncio.Queue()
        streamer = PriceStreamer(queue, None)
        for event in seen:
            await streamer._handle_price(event, source_market=market)
            queued = queue.get_nowait()
            if 'agg_id' in event:
                assert (queued['market'], queued['scalar_source_market']) == (market, market)
                assert (queued['agg_id'], queued['close'], queued['replay']) == (
                    event['agg_id'], event['price'], event['replay'],
                )
            else:
                assert queued == event
    finally:
        await client.stop()
