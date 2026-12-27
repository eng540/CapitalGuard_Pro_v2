"""Bounded, process-local display snapshots of already received Binance ticks."""
import math
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from threading import Lock

from .market_venue import FUTURES, SPOT, canonical_market

CARD_QUOTE_MAX_AGE = 10


def price_source_label(source, market) -> str:
    """Name the recorded price venue, or declare it unrecorded.

    Only a source the record actually carries is named (Binance Spot and
    Binance USD-M are separate paths); an absent or unknown source is
    declared «المصدر غير مسجل», never guessed from the market alone and
    never echoed as a raw internal code.
    """
    venue = canonical_market(market)
    name = str(source or '').strip().upper()
    if venue not in (SPOT, FUTURES):
        return 'المصدر غير مسجل'
    if name.startswith('BINANCE'):
        return 'Binance Spot' if venue == SPOT else 'Binance USD-M Futures'
    if name.startswith('COINGECKO'):
        return 'CoinGecko (تجميعي)'
    return 'المصدر غير مسجل'


@dataclass(frozen=True)
class CardObservedQuote:
    symbol: str
    market: str
    source: str
    price: Decimal
    observed_at: datetime


class StreamCardQuotes:
    MAX_KEYS = 512

    def __init__(self):
        self._quotes = OrderedDict()
        self._lock = Lock()

    def observe(self, market: str, packet: dict) -> None:
        symbol = packet.get('symbol')
        if market not in (SPOT, FUTURES) or not isinstance(symbol, str) or not symbol or symbol != symbol.upper():
            return
        key = (symbol, market)
        control = packet.get('control')
        if control is not None:
            if control in ('resync_start', 'degraded', 'unsubscribed'):
                with self._lock:
                    self._quotes.pop(key, None)
            return
        stamp = packet.get('venue_ts')
        if packet.get('replay') is not False or packet.get('window') or type(stamp) is not int:
            return
        # observe() runs for every aggTrade tick while get()/latest() are
        # rare display reads, so only the raw (price, stamp_ms) pair is
        # stored; Decimal/datetime construction is deferred to read time
        # with identical values. Validity/age checks are the same checks,
        # evaluated arithmetically instead of via Decimal/datetime objects.
        raw_price = packet.get('price')
        if isinstance(raw_price, bool):
            return
        if isinstance(raw_price, int):
            # An int is always finite; math.isfinite() would overflow on
            # a huge one (10**400) and abort tick processing, where the
            # previous Decimal(str(...)) path accepted it. Positivity is
            # the only check, exactly as before.
            if raw_price <= 0:
                return
        elif isinstance(raw_price, float):
            if not (math.isfinite(raw_price) and raw_price > 0):
                return
        elif isinstance(raw_price, Decimal):
            if not (raw_price.is_finite() and raw_price > 0):
                return
        else:
            try:
                price = Decimal(str(raw_price))
            except (InvalidOperation, ValueError):
                return
            if not (price.is_finite() and price > 0):
                return
        try:
            age = time.time() - stamp / 1000
        except OverflowError:
            # A huge stamp (10**400) overflowed the same division in the
            # previous implementation and the packet was ignored; keep
            # ignoring it instead of aborting the tick.
            return
        if not (0 <= age < CARD_QUOTE_MAX_AGE):
            return
        with self._lock:
            previous = self._quotes.get(key)
            if previous is not None and previous[1] > stamp:
                return
            self._quotes[key] = (raw_price, stamp)
            self._quotes.move_to_end(key)
            if len(self._quotes) > self.MAX_KEYS:
                self._quotes.popitem(last=False)

    @staticmethod
    def _materialize(symbol: str, market: str, raw_price, stamp: int) -> CardObservedQuote:
        return CardObservedQuote(
            symbol, market, 'BINANCE_WS',
            Decimal(str(raw_price)),
            datetime.fromtimestamp(stamp / 1000, timezone.utc),
        )

    def latest(self) -> CardObservedQuote | None:
        """Newest retained tick across symbols, whatever its age.

        Display quotes expire in seconds; the retained last tick is the
        stream-liveness evidence the owner status names with its time, so
        a stalled stream reads as an old timestamp, never as fresh.
        """
        with self._lock:
            items = list(self._quotes.items())
        if not items:
            return None
        (symbol, market), (raw_price, stamp) = max(items, key=lambda item: item[1][1])
        return self._materialize(symbol, market, raw_price, stamp)

    def get(self, symbol: str, market: str | None) -> CardObservedQuote | None:
        market = canonical_market(market)
        if market not in (SPOT, FUTURES):
            return None
        with self._lock:
            stored = self._quotes.get((symbol, market))
        if stored is None:
            return None
        raw_price, stamp = stored
        if not (0 <= time.time() - stamp / 1000 < CARD_QUOTE_MAX_AGE):
            return None
        return self._materialize(symbol, market, raw_price, stamp)
