"""Venue-timed input to the new Web MARKET path; never a receipt timestamp."""
import math
from datetime import datetime, timezone
from decimal import Decimal

from capitalguard.infrastructure.market.card_quotes import CARD_QUOTE_MAX_AGE, CardObservedQuote


def allowed_venue_quote_sources(market):
    return {'Spot': ('BINANCE_WS', 'BINANCE_SPOT_AGGTRADE'),
            'Futures': ('BINANCE_WS', 'BINANCE_REST')}.get(market, ())


def remaining_web_venue_ms(quote, symbol: str, market: str, *, now: datetime | None = None) -> int:
    if (not isinstance(quote, CardObservedQuote) or quote.symbol != symbol or quote.market != market
            or market not in ('Spot', 'Futures')
            or quote.source not in allowed_venue_quote_sources(market)
            or not isinstance(quote.observed_at, datetime) or quote.observed_at.utcoffset() is None
            or not isinstance(quote.price, Decimal) or not quote.price.is_finite() or quote.price <= 0
            or not math.isfinite(float(quote.price))):
        return 0
    age = ((now or datetime.now(timezone.utc)) - quote.observed_at).total_seconds()
    return max(0, int(1000 * (CARD_QUOTE_MAX_AGE - age))) if age >= 0 else 0


async def resolve_web_venue_quote(price_service, alert_service, symbol: str, market: str, *, cached_only: bool, clock=None):
    """Existing WS first, then an independently time-stamped print from the exact venue."""
    clock = clock or (lambda: datetime.now(timezone.utc))
    reader = getattr(alert_service, 'observed_card_quote', None)
    quote = reader(symbol, market) if callable(reader) else None
    remaining = remaining_web_venue_ms(quote, symbol, market, now=clock())
    if not remaining and market in ('Spot', 'Futures'):
        reader = getattr(price_service, 'get_timed_spot_quote' if market == 'Spot' else 'get_timed_futures_quote', None)
        if callable(reader):
            quote = await reader(symbol, cached_only=True) if cached_only else await reader(symbol)
            remaining = remaining_web_venue_ms(quote, symbol, market, now=clock())
    return (quote, remaining) if remaining else (None, 0)
