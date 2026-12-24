from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

_log = logging.getLogger(__name__)


def _bad(reason: str, strict: bool = False) -> Optional[Decimal]:
    # Invalid input: strict callers (cards) get None and show "not available"; the others still get 0 (logged).
    if strict:
        _log.warning("price_return_pct: invalid input (%s); unavailable", reason)
        return None
    _log.warning("price_return_pct: invalid input (%s); returning 0", reason)
    return Decimal("0")


def effective_entry(rec: Any) -> Any:
    """Result base of a recommendation: the recorded activation price (STOP_MARKET, H2) when present, else entry."""
    if isinstance(rec, dict):
        activation, base = rec.get("entry_activation_price"), rec.get("entry")
    else:
        activation, base = getattr(rec, "entry_activation_price", None), getattr(rec, "entry", None)
    return activation if activation is not None else base


def price_return_pct(entry: Any, exit_price: Any, side: Any, *, strict: bool = False) -> Optional[Decimal]:
    """Canonical unleveraged price-return percentage.

    strict=True returns None for invalid input (or a price <= 0) instead of 0 or -100%, so a display can say "not available".

    This metric is price return only. It is not exchange execution, realized
    monetary PnL, leverage-adjusted return, or portfolio return.
    """
    try:
        entry = getattr(entry, "value", entry)
        exit_price = getattr(exit_price, "value", exit_price)
        entry_dec = entry if isinstance(entry, Decimal) else Decimal(str(entry))
        exit_dec = exit_price if isinstance(exit_price, Decimal) else Decimal(str(exit_price))
        side_value = getattr(side, "value", side)
        side_upper = str(side_value or "").upper()
        if not entry_dec.is_finite() or entry_dec <= 0 or not exit_dec.is_finite():
            return _bad("entry/exit", strict)
        if strict and exit_dec <= 0:
            return _bad("exit<=0", strict)  # a price of 0 is a missing price, not a -100% result
        if side_upper == "LONG":
            return ((exit_dec - entry_dec) / entry_dec) * Decimal("100")
        if side_upper == "SHORT":
            return ((entry_dec - exit_dec) / entry_dec) * Decimal("100")
        return _bad("side", strict)
    except (InvalidOperation, TypeError, ValueError, ZeroDivisionError):
        return _bad("unparsable", strict)


def planned_reward_risk(entry: Decimal, stop: Decimal, target: Decimal, side: Any) -> Decimal | None:
    """Unleveraged planned reward over initial adverse risk, not a realized return.

    A stop at entry or already in profit no longer defines an initial risk denominator.
    """
    if any(not value.is_finite() or value <= 0 for value in (entry, stop, target)):
        return None
    direction = str(getattr(side, "value", side)).upper()
    if direction == "LONG" and stop < entry < target:
        return (target - entry) / (entry - stop)
    if direction == "SHORT" and target < entry < stop:
        return (entry - target) / (stop - entry)
    return None
