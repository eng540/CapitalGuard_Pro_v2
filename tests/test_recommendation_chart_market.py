from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from capitalguard.application.services.recommendation_chart_market import ChartCandleRead, chart_market
from capitalguard.infrastructure.market.binance_client import BinanceHistoricalCandle, HistoricalMarketProviderError
from capitalguard.infrastructure.market.card_quotes import CardObservedQuote

NOW = datetime(2026, 12, 18, 12, 10, tzinfo=timezone.utc)
HOUR = NOW.replace(minute=0)


def fixture_candle(opened, *, market='FUTURES', close_clock=True):
    return BinanceHistoricalCandle('BTCUSDT', market, '1h', opened, Decimal('10'), Decimal('12'), Decimal('9'),
                                    Decimal('11'), Decimal('100'), 'fixture',
                                    int((opened + timedelta(hours=1)).timestamp() * 1000) - 1 if close_clock else None)


def test_one_bounded_explicit_venue_request_no_open_candle_or_missing_close_metadata():
    client = Mock()
    client.get_historical_ohlcv.return_value = [fixture_candle(HOUR - timedelta(hours=n), close_clock=n != 2)
                                               for n in (0, 1, 2, 3)]
    read = ChartCandleRead(client, clock=lambda: 5)
    result = read.read('BTCUSDT', 'Futures', NOW)
    assert result['status'] == 'available'
    assert [row['time'] for row in result['rows']] == [int(HOUR.timestamp()) - n * 3600 for n in (3, 1)]
    assert read.read('BTCUSDT', 'Futures', NOW) == result
    assert read.read('BTCUSDT', 'Spot', NOW) is None  # no second outgoing call within the admission window
    client.get_historical_ohlcv.assert_called_once_with(symbol='BTCUSDT', market='FUTURES', interval='1h',
        start=HOUR - timedelta(hours=72), end=HOUR - timedelta(milliseconds=1), limit=72,
        timeout_seconds=2, max_retries=0)


def test_provider_outage_keeps_explicit_negative_cache_without_retry():
    client = Mock()
    client.get_historical_ohlcv.side_effect = HistoricalMarketProviderError('fixture outage')
    read = ChartCandleRead(client, clock=lambda: 5)
    assert read.read('BTCUSDT', 'Futures', NOW) is None
    assert read.read('BTCUSDT', 'Futures', NOW) is None
    assert client.get_historical_ohlcv.call_count == 1


@pytest.mark.asyncio
async def test_fresh_venue_quote_has_source_and_original_clock_even_when_candles_unavailable():
    async_reader = AsyncMock(return_value=CardObservedQuote('BTCUSDT', 'Futures', 'BINANCE_REST',
                                                           Decimal('140.25'), NOW - timedelta(seconds=2)))
    result = await chart_market('BTCUSDT', 'Futures', {'price_service': SimpleNamespace(get_timed_futures_quote=async_reader)},
                                read_candles=lambda *args: None, clock=lambda: NOW)
    assert result['candles'] == {'status': 'unavailable', 'rows': []}
    assert result['candle_source'] == {'id': 'BINANCE_FUTURES', 'name': 'Binance Futures'}
    assert result['quote'] == {'status': 'available', 'price': '140.25',
        'source': {'id': 'BINANCE_REST', 'name': 'Binance Futures REST'},
        'observed_at': (NOW - timedelta(seconds=2)).isoformat(),
        'expires_at': (NOW + timedelta(seconds=8)).isoformat(), 'remaining_ms': 8000}


@pytest.mark.asyncio
async def test_stale_quote_is_not_presented_as_available_and_never_substitutes_a_candle_close():
    reader = AsyncMock(return_value=CardObservedQuote('BTCUSDT', 'Spot', 'BINANCE_WS', Decimal('140'),
                                                      NOW - timedelta(seconds=10)))
    result = await chart_market('BTCUSDT', 'Spot', {'price_service': SimpleNamespace(get_timed_spot_quote=reader)},
        read_candles=lambda *args: {'status': 'stale', 'rows': [{'close': '139'}]}, clock=lambda: NOW)
    assert result['candles']['status'] == 'stale'
    assert result['quote'] == {'status': 'unavailable'}
