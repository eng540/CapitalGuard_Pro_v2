"""Independent entry levels (owner decision 57319353, 2026-12-04; cancels the old "two entries = range" rule).

Two entry prices in one post are two independent levels, never a range and never three zones. The weight of a level is
recorded only when the post states it; otherwise it is UNSPECIFIED. The full position size is never assumed to be filled,
no equal weights are applied, and without stated weights the financial result of the entries is UNRESOLVED. What is
reported per level is a market fact only: was the level touched, and when (candle open time of the first touch).
Pure functions, no I/O."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional, Sequence

UNSPECIFIED = "UNSPECIFIED"
MODEL = "INDEPENDENT_LEVELS"


def _d(v: Any) -> Optional[Decimal]:
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() and d > 0 else None


def entry_levels(entry: Any, entry_high: Any = None, weights: Optional[Sequence[Any]] = None) -> list[dict]:
    """The stated levels in the order written. `weights` is used only when it carries one stated value per level."""
    prices = [p for p in (_d(entry), _d(entry_high)) if p is not None]
    unique: list[Decimal] = []
    for p in prices:
        if p not in unique:
            unique.append(p)
    stated = list(weights) if weights is not None and len(list(weights)) == len(unique) and all(_d(w) is not None for w in weights) else None
    return [{"n": i, "price": str(p), "weight": str(_d(stated[i - 1])) if stated else UNSPECIFIED} for i, p in enumerate(unique, 1)]


def independent_levels(side: str, entry: Any, entry_high: Any, candles: Sequence[Any], start: datetime, weights: Optional[Sequence[Any]] = None) -> dict:
    """Per level: touched or not and the first touch time. A level is touched when a candle after `start` reaches it from the
    decision-price side (LONG: low <= level, SHORT: high >= level). No weights are invented and nothing is blended."""
    levels = entry_levels(entry, entry_high, weights)
    long = str(side or "").upper() == "LONG"
    begin = start if start.tzinfo else start.replace(tzinfo=timezone.utc)
    ordered = sorted((c for c in candles if getattr(c, "open_time", None) is not None and c.open_time >= begin.replace(second=0, microsecond=0)),
                     key=lambda c: c.open_time)
    out = []
    for lv in levels:
        price = Decimal(lv["price"])
        hit = next((c for c in ordered if (c.low <= price if long else c.high >= price)), None)
        out.append({**lv, "touched": hit is not None, "first_touch_candle_open": hit.open_time.isoformat() if hit is not None else None})
    stated = bool(levels) and all(lv["weight"] != UNSPECIFIED for lv in levels)
    return {"status": "OK", "mode": MODEL, "levels": out, "weights": "STATED" if stated else UNSPECIFIED,
            "full_size_assumed": False,
            "financial_result": "COMPUTABLE_FROM_STATED_WEIGHTS" if stated else "UNRESOLVED_WEIGHTS_UNSPECIFIED",
            "touched_count": sum(1 for lv in out if lv["touched"]), "level_count": len(out)}
