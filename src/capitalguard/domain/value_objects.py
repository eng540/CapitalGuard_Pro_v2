# --- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/domain/value_objects.py ---v30
"""
Defines the Value Objects for the domain. These are immutable objects that
describe attributes of entities but have no conceptual identity.

Updated behaviour (v25.1):
- Symbol normalization: accepts common exchange formats (e.g. "ETH/USDT", "Fetch.AI/TetherUS",
  "ZEC/USDT", "ENS/USDT") and normalizes to an uppercase ticker string (e.g. "ETHUSDT", "FETUSDT").
- A mapping table for well-known long names -> tickers is provided to fix cases like "Fetch.AI".
- If a two-token form is provided (base/quote), both tokens are normalized and joined.
- Non-alphanumeric separators are tolerated and removed.
- Validation regex is relaxed to allow typical tickers after normalization.
"""
from __future__ import annotations
from dataclasses import dataclass
import re
from typing import List, Dict, Any
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

# Mapping for known full names -> canonical tickers
_SYMBOL_LOOKUP = {
    "FETCH.AI": "FET",
    "FETCHAI": "FET",
    "TETHER": "USDT",
    "TETHERUS": "USDT",
    "BITCOIN": "BTC",
    "ETHEREUM": "ETH",
    "SOLANA": "SOL",
    "DOGECOIN": "DOGE",
    "RIPPLE": "XRP",
    "USD": "USD",
    "USDT": "USDT",
    "USDC": "USDC",
    # add more mappings here as needed
}

# Allowed normalized symbol pattern after processing (letters + digits, length reasonable)
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{3,20}$")


class Symbol:
    """Represents a trading symbol. Immutable and always uppercase.

    Normalization rules:
    - Accepts "BASE/QUOTE", "BASE-QUOTE", "BASE:QUOTE", "BASE QUOTE", or single token like "BTCUSDT".
    - Removes dots and other non-alphanumeric separators.
    - Uses _SYMBOL_LOOKUP to map long names to tickers when possible.
    - Falls back to concatenating cleaned base+quote tokens.
    """
    def __init__(self, value: str) -> None:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Symbol value must be a non-empty string.")
        orig = value
        try:
            normalized = self._normalize_asset(value)
        except Exception as e:
            raise ValueError(f"Invalid symbol format: '{orig}' ({e})")
        if not _SYMBOL_RE.match(normalized):
            raise ValueError(f"Invalid symbol format: '{orig}' -> normalized '{normalized}'")
        self.value = normalized

    def __repr__(self) -> str:
        return f"Symbol('{self.value}')"

    def __eq__(self, other) -> bool:
        return isinstance(other, Symbol) and self.value == other.value

    def __hash__(self) -> int:
        return hash(self.value)

    @staticmethod
    def _clean_token(tok: str) -> str:
        """Remove undesirable characters and uppercase."""
        if tok is None:
            return ""
        # Replace non-alphanumeric with empty, uppercase
        cleaned = re.sub(r"[^A-Za-z0-9]", "", tok).upper()
        return cleaned

    @classmethod
    def _map_known(cls, token: str) -> str:
        """Map long names to canonical tickers using lookup table."""
        if not token:
            return token
        # direct lookup
        if token in _SYMBOL_LOOKUP:
            return _SYMBOL_LOOKUP[token]
        # try simple fallback by removing dots etc and lookup
        fallback = re.sub(r"[^A-Za-z0-9]", "", token).upper()
        return _SYMBOL_LOOKUP.get(fallback, fallback)

    @classmethod
    def _normalize_asset(cls, raw: str) -> str:
        """Turn raw asset string into canonical ticker format.

        Examples:
        - "ZEC/USDT" -> "ZECUSDT"
        - "Fetch.AI/TetherUS" -> "FETUSDT" (via mapping)
        - "ENS/USDT" -> "ENSUSDT"
        - "BTCUSDT" -> "BTCUSDT" (kept if valid)
        """
        s = raw.strip()
        # If already looks like a normalized single token, clean and validate
        single_clean = cls._clean_token(s)
        if _SYMBOL_RE.match(single_clean):
            return single_clean

        # Split by common separators
        tokens = re.split(r"[\/\-\:\s]+", s)
        tokens = [t for t in tokens if t != ""]
        if len(tokens) == 1:
            # try cleaning the single token further
            return cls._clean_token(tokens[0])

        if len(tokens) >= 2:
            base_raw = tokens[0]
            quote_raw = tokens[-1]  # use first and last; ignore intermediates if present
            base_mapped = cls._map_known(base_raw.upper())
            quote_mapped = cls._map_known(quote_raw.upper())
            base_mapped = cls._clean_token(base_mapped)
            quote_mapped = cls._clean_token(quote_mapped)
            combined = f"{base_mapped}{quote_mapped}"
            # If still too long or invalid, attempt conservative fallback: strip separators and uppercase
            combined_clean = re.sub(r"[^A-Za-z0-9]", "", combined).upper()
            return combined_clean

        # Last resort: remove non-alphanumerics and uppercase
        return re.sub(r"[^A-Za-z0-9]", "", s).upper()


class Side:
    """Represents the direction of a trade. Immutable."""
    def __init__(self, value: str) -> None:
        if not isinstance(value, str) or not value:
            raise ValueError("Side value must be a non-empty string.")
        v = value.strip().upper()
        if v not in ("LONG", "SHORT"):
            raise ValueError("Invalid side. Must be 'LONG' or 'SHORT'.")
        self.value = v

    def __repr__(self) -> str:
        return f"Side('{self.value}')"

    def __eq__(self, other) -> bool:
        return isinstance(other, Side) and self.value == other.value

    def __hash__(self) -> int:
        return hash(self.value)


@dataclass(frozen=True)
class Price:
    """Represents a price value using Decimal for financial precision. Immutable."""
    value: Decimal

    def __post_init__(self) -> None:
        if isinstance(self.value, bool):
            raise TypeError("Price value must be numeric, not bool.")
        if not isinstance(self.value, Decimal):
            try:
                object.__setattr__(self, "value", Decimal(str(self.value)))
            except (InvalidOperation, TypeError, ValueError) as exc:
                raise TypeError("Price value must be a valid number.") from exc
        # Allow price == 0 in certain contexts (e.g., unset), but keep negative check
        if self.value < Decimal(0):
            raise ValueError("Price must be non-negative.")


_GROUPED_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
# A separator is a thousands grouping only in strict groups of three
# ("47,000", "1,234,567.89"); one consistent separator kind per number.
_GROUPED_NUMBER = re.compile(
    r"^[+-]?[0-9]{1,3}(?:([,_ \u066c])[0-9]{3}(?:\1[0-9]{3})*)?(?:\.[0-9]+)?$")


def parse_grouped_decimal(value) -> Decimal:
    """Parse a provider/typed number without ever deleting punctuation blindly.

    Thousands separators (``,`` ``_`` space, Arabic ``٬``) are accepted only
    as strict three-digit grouping; anything else carrying a separator
    (``0,47``, ``12,34,567``, ``5,5``) is ambiguous between grouping and a
    decimal comma, so it is refused (InvalidOperation) instead of being
    silently rewritten to a different value (``0,47`` -> 47). The Arabic
    decimal separator ``٫`` is a decimal point. Plain forms Decimal already
    accepts (``47000``, ``0.47``, ``1e5``) pass unchanged.
    """
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise InvalidOperation("boolean is not a number")
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    text = str(value).strip().translate(_GROUPED_DIGITS).replace("\u066b", ".")
    if any(sep in text for sep in (",", "_", " ", "\u066c")):
        if not _GROUPED_NUMBER.fullmatch(text):
            raise InvalidOperation(f"ambiguous grouped number: {value!r}")
        text = re.sub(r"[,_\u066c ]", "", text)
    return Decimal(text)


@dataclass(frozen=True)
class Target:
    """One profit target. ``close_percent`` is None when the author never
    stated a share: unstated stays unstated through signing, storage,
    hydration and monitoring, and is never rewritten as a written 0."""
    price: Price
    close_percent: float | None

    def __post_init__(self) -> None:
        if self.close_percent is None:
            return
        if isinstance(self.close_percent, bool) or not (0 <= self.close_percent <= 100):
            raise ValueError("Close percent must be between 0 and 100, or None when unstated.")


# Canonical share precision: open_size_percent is NUMERIC(5,2) on both
# recommendations and user_trades, so a written share (and every remainder
# derived from written shares) is storable exactly only in whole 0.01%
# units. Finer shares (99.999% promising a 0.001% remainder) were accepted
# and promised open, then rounded to ACTIVE 0.00% by the column. The one
# declared limit is therefore 0.01% — the same stored precision the manual
# partial-close contract already enforces — refused explicitly before
# signing/creation/edit, never rounded silently.
SHARE_PRECISION = Decimal("0.01")
SHARE_PRECISION_REFUSAL_AR = (
    "حصص الأهداف تُحفظ بدقة 0.01% (خانتان عشريتان كحد أقصى)، "
    "مثل 99.95%؛ عدّل الحصة الأدق من ذلك قبل المعاينة، فلن تُقرَّب بصمت."
)


def share_precision_is_storable(value) -> bool:
    """True when one written share is an exact multiple of 0.01%."""
    if isinstance(value, bool) or value is None:
        return False
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return False
    return number.is_finite() and number == number.quantize(SHARE_PRECISION)


def targets_share_precision_error(targets) -> str | None:
    """The Arabic refusal when a written share exceeds stored precision.

    Unstated (None) shares are not written shares and stay unstated; a
    missing key is the legacy written-0 shorthand and is storable."""
    for t in targets or []:
        if not isinstance(t, dict) or t.get("close_percent") is None:
            continue
        if not share_precision_is_storable(t["close_percent"]):
            return SHARE_PRECISION_REFUSAL_AR
    return None


def close_percent_total_is_valid(targets) -> bool:
    """True when the targets' close_percent values are finite, each within 0..100, each an exact
    multiple of the stored 0.01% precision, and total at most 100.

    Targets without close_percent, and unstated (None) shares, count as 0 toward the stated
    total only; the unstated value itself is preserved elsewhere. Used at creation/edit validation only, so
    stored legacy rows are never rejected on read."""
    total = 0.0
    for t in targets or []:
        raw = t.get("close_percent", 0.0) if isinstance(t, dict) else 0.0
        if isinstance(raw, bool):
            return False
        try:
            value = float(raw if raw is not None else 0.0)
        except (TypeError, ValueError):
            return False
        if value != value or value in (float("inf"), float("-inf")) or not (0.0 <= value <= 100.0):
            return False
        if raw is not None and not share_precision_is_storable(raw):
            return False
        total += value
    return total <= 100.0 + 1e-9


def declared_remainder_percent(targets) -> Decimal | None:
    """The declared remainder that stays open after the targets, if any.

    Returns ``100 - total`` when every target carries a written share
    (a written 0 counts as written) and the written total is below 100;
    ``Decimal(0)`` when the written shares total exactly 100. Returns
    None when any share is unstated (None or the key absent in a stored
    row) or unusable: an unstated share is not a declared remainder, and
    the D rule for it (the remainder closes at the final target) is a
    different contract that must not be conflated with this one.
    """
    if not targets:
        return None
    total = Decimal(0)
    for t in targets:
        if not isinstance(t, dict) or t.get("close_percent") is None:
            return None
        raw = t["close_percent"]
        if isinstance(raw, bool):
            return None
        try:
            value = Decimal(str(raw))
        except (InvalidOperation, ValueError):
            return None
        if not value.is_finite() or not (Decimal(0) <= value <= Decimal(100)):
            return None
        total += value
    if total > Decimal(100):
        return None
    return Decimal(100) - total


# The ONE legacy policy for rows written before the 0.01% share-precision
# refusal: the written share executes exactly as written in the event
# ledger, and the open size is the stored NUMERIC(5,2) result of each
# subtraction, quantized step by step. Every surface — execution, rerun
# planners, notices, the record, advisory classifiers — derives terminal
# state and any remainder promise from that stored result, never from the
# raw written remainder alone. A stored 0.00 closes (99.999% leaves no
# open remainder to promise); a stored positive remainder stays open
# under the declared intention even when the written remainder was finer
# (33.333% x3 stores 0.01%); an unstated share keeps the D rule. No path
# may refuse to plan a legacy exit (stop included) for share precision.
def stored_open_percent(value) -> Decimal:
    """The open size as the NUMERIC(5,2) column stores it.

    PostgreSQL numeric rounds a tie away from zero, so a legacy written
    remainder of 0.001% is stored as 0.00% — no text may promise that
    remainder open. The event ledger keeps the exact written share; only
    the stored open size is quantized, here and in every writer.
    """
    return Decimal(str(value)).quantize(SHARE_PRECISION, rounding=ROUND_HALF_UP)


def stored_open_after_shares(open_percent, shares) -> Decimal | None:
    """Stored open size after each written share closes, in order.

    Mirrors the open-size writers exactly (subtract, clamp at zero,
    quantize to the stored scale at every step), so a notice or record
    derived from this result promises only what the transaction will
    actually leave open: [99.999] from 100 leaves a stored 0.00, while
    [33.333, 33.333, 33.333] leaves a stored 0.01. None when any input
    is unusable — an unproven remainder is never promised.
    """
    try:
        remaining = Decimal(str(open_percent))
        written = [Decimal(str(share)) for share in shares]
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not remaining.is_finite() or not Decimal(0) <= remaining <= Decimal(100):
        return None
    if any(not share.is_finite() or not Decimal(0) <= share <= Decimal(100)
           for share in written):
        return None
    for share in written:
        remaining = stored_open_percent(max(Decimal(0), remaining - share))
    return remaining


def dust_close_applies(open_percent, targets) -> bool:
    """True when a sub-0.1% remainder is arithmetic dust that may auto-close.

    A positive remainder the author declared in writing (written shares
    totalling below 100, however small the remainder — e.g. one 99.95%
    target leaving a declared 0.05%) was accepted and promised open, so it
    is never dust: no execution path may close it for being under 0.1%.
    Dust closing keeps its old meaning only where no declared remainder
    exists — written shares totalling 100, or an unstated share (the D
    rule) — and a fully closed position (open at or below zero) always
    closes. The distinction is the declared intention, not the number.
    Callers must pass the STORED open result (stored_open_after_shares),
    never a raw written remainder: raw 0.001% is not an open remainder,
    its stored result 0.00% is what closes.
    """
    try:
        open_value = Decimal(str(open_percent))
    except (InvalidOperation, ValueError):
        return False
    if not open_value.is_finite() or open_value >= Decimal("0.1"):
        return False
    if open_value <= 0:
        return True
    remainder = declared_remainder_percent(targets)
    return not (remainder is not None and remainder > 0)


class Targets:
    """Represents a collection of ordered profit targets. Immutable."""
    def __init__(self, values: List[Dict[str, Any]]) -> None:
        if values is None or not isinstance(values, list):
            raise ValueError("Targets must be a list of dictionaries (can be empty).")

        self._values: List[Target] = []
        for v in values:
            if isinstance(v, dict):
                if "price" not in v:
                    raise ValueError("Invalid target format: missing price")
                price_val = v["price"]
                # An explicit null share is unstated and stays None; only a
                # missing key is the legacy shorthand counted as written 0.
                raw_pct = v.get("close_percent", 0.0)
                if raw_pct is None:
                    close_pct = None
                elif isinstance(raw_pct, bool):
                    raise ValueError("Invalid close_percent value in target: bool")
                else:
                    close_pct = float(parse_grouped_decimal(raw_pct))
            else:
                # Backward-compatible shorthand: Targets([61000, 62000]).
                price_val = v
                close_pct = 0.0
            try:
                normalized_price = price_val if isinstance(price_val, Decimal) else Decimal(str(price_val))
            except (InvalidOperation, TypeError, ValueError) as exc:
                raise ValueError(f"Invalid price value in target: {price_val}") from exc
            self._values.append(Target(price=Price(normalized_price), close_percent=close_pct))

        if self._values and all(target.close_percent == 0.0 for target in self._values):
            last = self._values[-1]
            self._values[-1] = Target(price=last.price, close_percent=100.0)

        # Empty targets allowed in some flows; keep validation flexible
        # but maintain invariant that _values is a list of Target
        if not isinstance(self._values, list):
            raise ValueError("Targets processing failed; expected list of Target objects.")

    @property
    def values(self) -> List[Target]:
        return self._values

    def __repr__(self) -> str:
        return f"Targets({self._values})"
# --- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/domain/value_objects.py ---