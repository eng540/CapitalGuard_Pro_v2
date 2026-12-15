"""Internal reviewed terms for Telegram MARKET creation, not a wire contract."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re

VENUE = 'VENUE_OBSERVED'
MANUAL = 'ANALYST_MANUAL'
REVIEW_KEY = '_telegram_market_review'


def positive_price(raw) -> Decimal | None:
    try:
        price = Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return price if price.is_finite() and price > 0 else None


def exact_manual_price(raw) -> Decimal | None:
    """Reject prices that cannot round-trip unchanged through Numeric(20,8)."""
    price = positive_price(raw)
    if price is None or price > Decimal('999999999999.99999999'):
        return None
    return price if price == price.quantize(Decimal('0.00000001')) else None


def parse_explicit_manual_price(raw: str) -> Decimal | None:
    # Parse the actual typed number, not a calculator or multiplier that can round.
    text = raw.translate(str.maketrans('٠١٢٣٤٥٦٧٨٩٫', '0123456789.'))
    if re.fullmatch(r'[0-9]{1,12}(?:\.[0-9]{1,8})?', text) is None:
        return None
    return exact_manual_price(text)


def financial_terms(draft) -> tuple:
    return (
        str(draft['asset']).strip().upper(), str(draft.get('market', 'Futures')).strip().upper(),
        str(draft['side']).strip().upper(), positive_price(draft['entry']), positive_price(draft['stop_loss']),
        tuple((positive_price(target['price']), Decimal(str(target.get('close_percent', 0))))
              for target in draft['targets']),
    )


@dataclass(frozen=True)
class TelegramMarketReview:
    actor_id: int
    origin: str
    revision: str
    terms: tuple

    @property
    def entry(self) -> Decimal:
        return self.terms[3]

    def as_state(self) -> tuple:
        # Existing Redis persistence only serializes approved primitives.
        return (self.actor_id, self.origin, self.revision, self.terms)

    @classmethod
    def from_state(cls, state) -> 'TelegramMarketReview | None':
        if type(state) is not tuple or len(state) != 4:
            return None
        actor_id, origin, revision, terms = state
        if (type(actor_id) is not int or actor_id <= 0 or origin not in (VENUE, MANUAL)
                or not isinstance(revision, str) or len(revision) != 36
                or type(terms) is not tuple or len(terms) != 6 or positive_price(terms[3]) is None):
            return None
        return cls(actor_id, origin, revision, terms)
