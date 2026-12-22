"""Independent entry levels (Stage-1 owner decision 2026-12-22).

N entry levels, no count limit, never a range. A level's weight is recorded
only when stated; otherwise it is UNSPECIFIED (None in the data contract,
never 0 and never an equal split). Without stated weights the path still runs:
each level's activation (touch) is recorded, and the aggregate return/R stay
unresolved. Pure functions, no I/O."""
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


def entry_levels(entry: Any, entry_high: Any = None, weights: Optional[Sequence[Any]] = None,
                 levels: Optional[Sequence[Any]] = None) -> list[dict]:
    """The stated levels in written order. `levels` carries N prices (or
    {price, weight_pct} dicts); the legacy entry/entry_high pair still works."""
    rows: list[tuple[Decimal, Any]] = []
    if levels:
        for lv in levels:
            if isinstance(lv, dict):
                price, weight = _d(lv.get("price")), lv.get("weight_pct", lv.get("weight"))
            else:
                price, weight = _d(lv), None
            if price is not None:
                rows.append((price, weight))
    else:
        rows = [(p, None) for p in (_d(entry), _d(entry_high)) if p is not None]
    unique: list[tuple[Decimal, Any]] = []
    for price, weight in rows:
        if price not in [p for p, _w in unique]:
            unique.append((price, weight))
    if weights is not None:
        weights = list(weights)
        stated = weights if len(weights) == len(unique) and all(_d(w) is not None for w in weights) else None
    else:
        stated = [w for _p, w in unique] if unique and all(_d(w) is not None for _p, w in unique) else None
    return [{"n": i, "price": str(p),
             "weight": str(_d(stated[i - 1])) if stated else UNSPECIFIED}
            for i, (p, _w) in enumerate(unique, 1)]


def independent_levels(side: str, entry: Any, entry_high: Any, candles: Sequence[Any], start: datetime,
                       weights: Optional[Sequence[Any]] = None,
                       levels: Optional[Sequence[Any]] = None) -> dict:
    """Per level: touched or not and the first touch time. No weights are
    invented and nothing is blended; without stated weights the financial
    result is unresolved while activations are still recorded."""
    lvls = entry_levels(entry, entry_high, weights, levels=levels)
    long = str(side or "").upper() == "LONG"
    begin = start if start.tzinfo else start.replace(tzinfo=timezone.utc)
    ordered = sorted((c for c in candles if getattr(c, "open_time", None) is not None and c.open_time >= begin.replace(second=0, microsecond=0)),
                     key=lambda c: c.open_time)
    out = []
    for lv in lvls:
        price = Decimal(lv["price"])
        hit = next((c for c in ordered if (c.low <= price if long else c.high >= price)), None)
        out.append({**lv, "touched": hit is not None,
                    "first_touch_candle_open": hit.open_time.isoformat() if hit is not None else None})
    stated = bool(lvls) and all(lv["weight"] != UNSPECIFIED for lv in lvls)
    return {"status": "OK", "mode": MODEL, "levels": out, "weights": "STATED" if stated else UNSPECIFIED,
            "full_size_assumed": False,
            "financial_result": "COMPUTABLE_FROM_STATED_WEIGHTS" if stated else "UNRESOLVED_WEIGHTS_UNSPECIFIED",
            "touched_count": sum(1 for lv in out if lv["touched"]), "level_count": len(out)}
