"""D2 option A (owner 57319353): weighted return on an actual exits record, kept apart from the last-exit return,
price return apart from margin return. Pure functions, no I/O. A position without an exits record is LEGACY_NO_EXITS:
its stored percentage is never relabelled as weighted."""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Optional, Sequence

LEGACY = "LEGACY_NO_EXITS"
WEIGHTED = "WEIGHTED_EXITS"
INCOMPLETE = "EXITS_INCOMPLETE"


def _d(v: Any) -> Optional[Decimal]:
    try:
        d = Decimal(str(v))
    except Exception:
        return None
    return d if d.is_finite() else None


def price_return_pct(entry: Any, exit_price: Any, side: str) -> Optional[Decimal]:
    e, x = _d(entry), _d(exit_price)
    if not e or e <= 0 or x is None or x <= 0:
        return None
    r = (x - e) / e * 100
    return -r if str(side).upper() == "SHORT" else r


def position_result(entry: Any, side: str, exits: Optional[Sequence[dict]], leverage: Any = None) -> dict:
    """exits: [{"price":..., "pct":...}] where pct is the share of the ORIGINAL position closed there (0..100)."""
    if not exits:
        return {"basis": LEGACY, "weighted_price_return_pct": None, "last_exit_price_return_pct": None}
    rows = []
    for ex in exits:
        p, w = _d(ex.get("price")), _d(ex.get("pct"))
        if p is None or w is None or w <= 0 or price_return_pct(entry, p, side) is None:
            return {"basis": INCOMPLETE, "weighted_price_return_pct": None, "last_exit_price_return_pct": None}
        rows.append((p, w))
    total = sum(w for _, w in rows)
    last = price_return_pct(entry, rows[-1][0], side)
    if total > 100:
        return {"basis": INCOMPLETE, "weighted_price_return_pct": None, "last_exit_price_return_pct": last}
    weighted = sum(price_return_pct(entry, p, side) * w for p, w in rows) / Decimal(100)
    lev = _d(leverage)
    return {"basis": WEIGHTED, "closed_pct": total, "open_pct": Decimal(100) - total,
            "weighted_price_return_pct": weighted, "last_exit_price_return_pct": last,
            "weighted_margin_return_pct": weighted * lev if lev and lev > 0 else None}
