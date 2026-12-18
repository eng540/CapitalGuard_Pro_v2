"""Bounded read-only market snapshot for the chart; uses Core's venue clients."""
from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from threading import Lock
from time import monotonic

from capitalguard.application.services.web_venue_quote import remaining_web_venue_ms, resolve_web_venue_quote
from capitalguard.infrastructure.market.binance_client import BinanceClient, HistoricalMarketProviderError
from capitalguard.infrastructure.market.card_quotes import CARD_QUOTE_MAX_AGE

log = logging.getLogger(__name__)
WINDOW_HOURS = 72
_CANDLE_SOURCES = {
    "Spot": {"id": "BINANCE_SPOT", "name": "Binance Spot"},
    "Futures": {"id": "BINANCE_FUTURES", "name": "Binance Futures"},
}
_QUOTE_NAMES = {"BINANCE_WS": "Binance WebSocket", "BINANCE_REST": "Binance Futures REST",
                "BINANCE_SPOT_AGGTRADE": "Binance Spot AggTrade"}
_INTERVAL = timedelta(hours=1)


def _iso(value):
    return value.isoformat()


class ChartCandleRead:
    """One in-flight fetch per process, one new fetch per second at most.

    Core's existing Binance provider enforces the shared durable Retry-After gate.
    No retry loop, background refresh, candles substitution, or cross-venue fallback.
    """

    def __init__(self, client=None, clock=monotonic):
        self._client = client or BinanceClient()
        self._clock = clock
        self._cache = OrderedDict()
        self._send_lock = Lock()
        self._lock = Lock()
        self._next_send = 0.0

    def read(self, symbol, market, now):
        end = now.replace(minute=0, second=0, microsecond=0)
        start = end - WINDOW_HOURS * _INTERVAL
        key = (symbol, market, end)
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and self._clock() < cached[0]:
                self._cache.move_to_end(key)
                return cached[1]
            if self._clock() < self._next_send or not self._send_lock.acquire(blocking=False):
                return None
            self._next_send = self._clock() + 1
        try:
            self._fetch(symbol, market, start, end, key)
            with self._lock:
                return self._cache[key][1]
        finally:
            self._send_lock.release()

    def _fetch(self, symbol, market, start, end, key):
        try:
            rows = self._client.get_historical_ohlcv(
                symbol=symbol, market=market.upper(), interval='1h', start=start,
                end=end - timedelta(milliseconds=1), limit=WINDOW_HOURS,
                timeout_seconds=2, max_retries=0,
            )
            found = []
            for row in rows:
                if (row.symbol != symbol or row.market != market.upper() or row.interval != '1h'
                        or not start <= row.open_time < end or row.open_time.utcoffset() != timedelta(0)
                        or row.open_time.minute or row.open_time.second or row.open_time.microsecond
                        or row.close_time_ms != int((row.open_time + _INTERVAL).timestamp() * 1000) - 1
                        or not 0 < row.low <= min(row.open, row.close) <= max(row.open, row.close) <= row.high):
                    continue
                found.append({
                    'time': int(row.open_time.timestamp()), 'open': format(row.open, 'f'),
                    'high': format(row.high, 'f'), 'low': format(row.low, 'f'), 'close': format(row.close, 'f'),
                })
            candles = sorted({row['time']: row for row in found}.values(), key=lambda row: row['time'])
        except HistoricalMarketProviderError as exc:
            log.info('Chart candles unavailable (%s)', type(exc).__name__)
            candles = []
        result = None if not candles else {
            'status': 'available' if candles[-1]['time'] == int((end - _INTERVAL).timestamp()) else 'stale',
            'rows': candles,
        }
        with self._lock:
            self._cache[key] = (self._clock() + (60 if result else 15), result)
            self._cache.move_to_end(key)
            if len(self._cache) > 128:
                self._cache.popitem(last=False)


_chart_candles = ChartCandleRead()


async def chart_market(symbol, market, services, *, read_candles=_chart_candles.read, clock=None):
    clock = clock or (lambda: datetime.now(timezone.utc))
    now = clock()
    end = now.replace(minute=0, second=0, microsecond=0)

    async def load_quote():
        try:
            # Price service already owns venue timing, cache and upstream quote admission.
            quote, _ = await asyncio.wait_for(resolve_web_venue_quote(
                services.get('price_service'), services.get('alert_service'), symbol, market,
                cached_only=False, clock=clock,
            ), timeout=2.5)
            return quote
        except Exception as exc:
            log.info('Chart venue quote unavailable (%s)', type(exc).__name__)
            return None

    async def load_candles():
        try:
            return await asyncio.to_thread(read_candles, symbol, market, now)
        except Exception as exc:
            log.info('Chart candles unavailable (%s)', type(exc).__name__)
            return None

    candles, quote = await asyncio.gather(load_candles(), load_quote())
    as_of = clock()
    remaining = remaining_web_venue_ms(quote, symbol, market, now=as_of)
    return {
        'ok': True, 'schema_version': 'recommendation-chart-market.1', 'asset': symbol, 'market': market,
        'interval': '1h', 'window_hours': WINDOW_HOURS,
        'window_start': _iso(end - WINDOW_HOURS * _INTERVAL), 'window_end': _iso(end),
        'as_of': _iso(as_of), 'candle_source': _CANDLE_SOURCES[market],
        'candles': candles or {'status': 'unavailable', 'rows': []},
        'quote': {
            'status': 'available', 'price': format(quote.price, 'f'),
            'source': {'id': quote.source, 'name': _QUOTE_NAMES[quote.source]}, 'observed_at': _iso(quote.observed_at),
            'expires_at': _iso(quote.observed_at + timedelta(seconds=CARD_QUOTE_MAX_AGE)),
            'remaining_ms': remaining,
        } if remaining else {'status': 'unavailable'},
    }
