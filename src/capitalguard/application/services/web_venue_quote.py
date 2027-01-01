"""Venue-timed input to the new Web MARKET path; never a receipt timestamp."""
import math
from datetime import datetime, timezone
from decimal import Decimal

from capitalguard.infrastructure.market.card_quotes import CARD_QUOTE_MAX_AGE, CardObservedQuote

# A stream quote this close to the documented-age bound is not handed to a
# preview/confirmation as-is when a fresher print of the same venue can be
# fetched: the preview would be born near expiry (witnessed ~3s of life on
# a small asset) and the approval press would meet an expired quote. The
# bound itself never moves; the fresher of the two documented quotes wins.
NEAR_EXPIRY_REMAINING_MS = 5000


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
    """Existing WS first, then an independently time-stamped print from the exact venue.

    A near-expiry WS quote (under NEAR_EXPIRY_REMAINING_MS of documented
    life) also tries the timed REST print when the caller allows a fetch,
    and the fresher documented quote wins; if REST yields nothing fresher,
    the WS quote stands only while it is still inside the bound at the
    decision moment. Cached-only readers never fetch for near-expiry.
    """
    clock = clock or (lambda: datetime.now(timezone.utc))
    reader = getattr(alert_service, 'observed_card_quote', None)
    quote = reader(symbol, market) if callable(reader) else None
    remaining = remaining_web_venue_ms(quote, symbol, market, now=clock())
    if market in ('Spot', 'Futures') and (
            not remaining or (not cached_only and remaining < NEAR_EXPIRY_REMAINING_MS)):
        reader = getattr(price_service, 'get_timed_spot_quote' if market == 'Spot' else 'get_timed_futures_quote', None)
        if callable(reader):
            fetched = await reader(symbol, cached_only=True) if cached_only else await reader(symbol)
            fetched_remaining = remaining_web_venue_ms(fetched, symbol, market, now=clock())
            if fetched_remaining > remaining:
                quote, remaining = fetched, fetched_remaining
            elif remaining:
                # The fetch may have outlived the stream quote; re-judge it
                # at the decision moment instead of returning it expired.
                remaining = remaining_web_venue_ms(quote, symbol, market, now=clock())
    return (quote, remaining) if remaining else (None, 0)
