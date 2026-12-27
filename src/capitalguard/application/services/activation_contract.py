"""One activation/invalidation contract for live ticks and historical candles.

Owner decisions 2026-12-22 (plan stages 3-5): a LIMIT order on the wrong
side of the market never activates before price actually touches the entry;
a stop touched before entry invalidates the plan; a target touched before
entry is ignored for a single entry (zone cancellation is the zone model's
own declared rule); a candle that opens beyond a level fills/exits at its
open price, never at the better level price; entry+stop/target inside one
candle with no proven order is ambiguous, never guessed.

Pure functions only: no database, no network, no reading of post text.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Optional


def _d(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    # Hot path: live ticks and index levels already arrive as Decimal.
    # Rebuilding Decimal(str(value)) per level check is pure waste; the
    # validity conditions below are exactly the ones applied after the
    # string round-trip, so the result is identical.
    if isinstance(value, Decimal):
        return value if value.is_finite() and value > 0 else None
    try:
        out = Decimal(str(value).replace(",", ""))
    except (InvalidOperation, ValueError):
        return None
    return out if out.is_finite() and out > 0 else None


def _side(side: Any) -> Optional[str]:
    if side == "LONG" or side == "SHORT":
        return side
    s = str(getattr(side, "value", side) or "").strip().upper()
    return s if s in {"LONG", "SHORT"} else None


def _order(order_type: Any) -> str:
    return str(getattr(order_type, "value", order_type) or "LIMIT").strip().upper()


def limit_wrong_side(side: Any, entry: Any, reference_price: Any) -> bool:
    """True when a LIMIT entry sits on the breakout side of the market:
    LONG entry above the current price, SHORT entry below it. Such an order
    would fill immediately under a naive ``price <= entry`` predicate."""
    s, e, ref = _side(side), _d(entry), _d(reference_price)
    if s is None or e is None or ref is None:
        return False
    return e > ref if s == "LONG" else e < ref


def entry_side_valid(side: Any, order_type: Any, entry: Any, reference_price: Any) -> bool:
    """Creation-side validity against a known current price. LIMIT must wait
    for price to come to it; STOP_MARKET must still be ahead of price."""
    s, e, ref = _side(side), _d(entry), _d(reference_price)
    if s is None or e is None or ref is None:
        return False
    order = _order(order_type)
    if order == "LIMIT":
        return e <= ref if s == "LONG" else e >= ref
    if order == "STOP_MARKET":
        return e > ref if s == "LONG" else e < ref
    return True  # MARKET fills at the venue price; no side to check


def entry_touched(side: Any, order_type: Any, entry: Any, *, low: Any, high: Any,
                  reference_price: Any = None) -> bool:
    """Has the observed range [low, high] actually reached the entry?

    With a reference (publication/creation) price the approach side is
    known: a limit-side entry is reached when price comes down/up to it, a
    far-side entry only when price travels to it — either way the range
    must reach the level, so a wrong-side LIMIT never fires on a tick that
    merely sits beyond it. Without a reference only containment of the
    level in the range proves a touch."""
    s, e, lo, hi = _side(side), _d(entry), _d(low), _d(high)
    if s is None or e is None or lo is None or hi is None:
        return False
    order = _order(order_type)
    if order == "MARKET":
        return True
    if order == "STOP_MARKET":
        return hi >= e if s == "LONG" else lo <= e
    ref = _d(reference_price)
    if ref is None:
        return lo <= e <= hi
    if s == "LONG":
        return lo <= e if e < ref else hi >= e
    return hi >= e if e > ref else lo <= e


def gap_fill_price(side: Any, order_type: Any, entry: Any, *, open_price: Any,
                   reference_price: Any = None) -> Optional[tuple[str, Decimal]]:
    """(kind, fill price) when the candle opens beyond the entry, else None.
    The fill is the open — the price that actually existed — never the
    better written level."""
    s, e, o = _side(side), _d(entry), _d(open_price)
    if s is None or e is None or o is None:
        return None
    order = _order(order_type)
    if order == "STOP_MARKET":
        beyond = o > e if s == "LONG" else o < e
        return ("GAP_OPEN", o) if beyond else None
    if order != "LIMIT":
        return None
    ref = _d(reference_price)
    if ref is None:
        return None  # unknown approach side: the open proves nothing
    if s == "LONG":
        beyond = o < e if e < ref else o > e
    else:
        beyond = o > e if e > ref else o < e
    return ("GAP_OPEN", o) if beyond else None


def level_touched(side: Any, level: Any, *, low: Any, high: Any, kind: str) -> bool:
    """Target/stop touch inside an observed range."""
    s, lv, lo, hi = _side(side), _d(level), _d(low), _d(high)
    if s is None or lv is None or lo is None or hi is None:
        return False
    if str(kind or "").upper().startswith("TP") or str(kind or "").upper() == "TARGET":
        return hi >= lv if s == "LONG" else lo <= lv
    return lo <= lv if s == "LONG" else hi >= lv  # SL / STOP


def gap_exit_price(side: Any, level: Any, *, open_price: Any, is_stop: bool) -> tuple[Decimal, str]:
    """Exit price for a target/stop: the candle open when it opens beyond
    the level (never better than the level for a stop), else the level."""
    s, lv, o = _side(side), _d(level), _d(open_price)
    if s is None or lv is None:
        return (lv, "LEVEL")  # type: ignore[return-value]
    if o is None:
        return (lv, "LEVEL")
    if is_stop:
        beyond = o < lv if s == "LONG" else o > lv
    else:
        beyond = o > lv if s == "LONG" else o < lv
    return (o, "GAP_OPEN") if beyond else (lv, "LEVEL")


def pre_entry_decision(side: Any, *, entry_touched_now: bool, stop_touched_now: bool,
                       target_touched_now: bool, historical_candle: bool) -> str:
    """One pre-entry verdict shared by live and historical paths.

    Returns ACTIVATE / INVALIDATE_STOP_BEFORE_ENTRY / IGNORE_TARGET /
    AMBIGUOUS / WAIT. A target before entry never counts and never closes
    a single-entry plan; a stop before entry invalidates it. Inside one
    historical candle, entry together with stop/target has no proven
    order: AMBIGUOUS. On a live tick sequence the stop wins a same-tick
    tie (the order the tick stream proves)."""
    if stop_touched_now and not entry_touched_now:
        return "INVALIDATE_STOP_BEFORE_ENTRY"
    if entry_touched_now and (stop_touched_now or target_touched_now):
        if historical_candle:
            return "AMBIGUOUS"
        return "INVALIDATE_STOP_BEFORE_ENTRY" if stop_touched_now else "ACTIVATE"
    if entry_touched_now:
        return "ACTIVATE"
    if target_touched_now:
        return "IGNORE_TARGET"
    return "WAIT"
