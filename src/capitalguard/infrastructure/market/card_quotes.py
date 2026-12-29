"""Bounded, process-local display snapshots of already received Binance ticks."""
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from threading import Lock

from .market_venue import FUTURES, SPOT, canonical_market

CARD_QUOTE_MAX_AGE = 10

# The venue-timed sources a card quote may carry, per market: the stream
# tick, or the timed REST print of that same venue (Futures ticker time,
# Spot aggTrade print time). A source from the other venue never proves
# this market's price.
CARD_QUOTE_SOURCES = {
    SPOT: ('BINANCE_WS', 'BINANCE_SPOT_AGGTRADE'),
    FUTURES: ('BINANCE_WS', 'BINANCE_REST'),
}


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
        try:
            price = Decimal(str(packet.get('price')))
            observed_at = datetime.fromtimestamp(stamp / 1000, timezone.utc)
        except (InvalidOperation, OverflowError, OSError, ValueError):
            return
        age = (datetime.now(timezone.utc) - observed_at).total_seconds()
        if not (price.is_finite() and price > 0 and 0 <= age < CARD_QUOTE_MAX_AGE):
            return
        quote = CardObservedQuote(symbol, market, 'BINANCE_WS', price, observed_at)
        with self._lock:
            previous = self._quotes.get(key)
            if previous is not None and previous.observed_at > observed_at:
                return
            self._quotes[key] = quote
            self._quotes.move_to_end(key)
            if len(self._quotes) > self.MAX_KEYS:
                self._quotes.popitem(last=False)

    def latest(self) -> CardObservedQuote | None:
        """Newest retained tick across symbols, whatever its age.

        Display quotes expire in seconds; the retained last tick is the
        stream-liveness evidence the owner status names with its time, so
        a stalled stream reads as an old timestamp, never as fresh.
        """
        with self._lock:
            quotes = list(self._quotes.values())
        return max(quotes, key=lambda q: q.observed_at) if quotes else None

    def get(self, symbol: str, market: str | None) -> CardObservedQuote | None:
        market = canonical_market(market)
        if market not in (SPOT, FUTURES):
            return None
        with self._lock:
            quote = self._quotes.get((symbol, market))
        if quote is None or not (0 <= (datetime.now(timezone.utc) - quote.observed_at).total_seconds() < CARD_QUOTE_MAX_AGE):
            return None
        return quote
