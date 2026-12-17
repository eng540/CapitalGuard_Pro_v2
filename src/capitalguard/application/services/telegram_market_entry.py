"""MARKET price helpers and historical provenance labels."""
from decimal import Decimal, InvalidOperation

VENUE = 'VENUE_OBSERVED'
MANUAL = 'ANALYST_MANUAL'
REVIEW_KEY = '_telegram_market_review'


def positive_price(raw) -> Decimal | None:
    try:
        price = Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return price if price.is_finite() and price > 0 else None


def exact_storable_price(raw) -> Decimal | None:
    """Reject prices that cannot round-trip unchanged through Numeric(20,8)."""
    price = positive_price(raw)
    if price is None or price > Decimal('999999999999.99999999'):
        return None
    return price if price == price.quantize(Decimal('0.00000001')) else None
