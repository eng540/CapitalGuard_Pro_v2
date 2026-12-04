"""Pure indicators over candle rows [open_time_ms, open, high, low, close] (audit P2). No DB, no network.
Unleveraged price percentages. Candle extremes are bounds, not proof of an execution price."""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Optional, Sequence

from capitalguard.application.services.position_returns import price_return_pct, _d


def coverage(rows: Sequence[Sequence[Any]], start_ms: int, end_ms: int, interval_ms: int = 60_000) -> dict:
    """Share of the expected candles in [start_ms, end_ms) that are present, plus the count of gaps. Duplicates count once."""
    if end_ms <= start_ms or interval_ms <= 0:
        return {"expected": 0, "present": 0, "ratio": None, "gaps": 0, "status": "NONE"}
    first = (start_ms // interval_ms) * interval_ms
    expected = max(0, -(-(end_ms - first) // interval_ms))
    have = {int(r[0]) for r in rows if first <= int(r[0]) < end_ms}
    present = len(have)
    gaps, prev = 0, None
    for t in sorted(have):
        if prev is not None and t - prev > interval_ms:
            gaps += 1
        prev = t
    ratio = (Decimal(present) / Decimal(expected)) if expected else None
    status = "NONE" if present == 0 else "COMPLETE" if present >= expected else "GAPS" if gaps else "PARTIAL_WINDOW"
    return {"expected": expected, "present": present, "ratio": ratio, "gaps": gaps, "status": status}


def mfe_mae(entry: Any, side: str, rows: Sequence[Sequence[Any]], from_ms: int, to_ms: int) -> dict:
    """Max favorable / max adverse excursion in % between from_ms and to_ms (candle open times, inclusive from, exclusive to).
    MAE is reported as a non-positive number. None when no candle falls in the window."""
    sel = [r for r in rows if from_ms <= int(r[0]) < to_ms]
    if not sel or _d(entry) is None:
        return {"mfe_pct": None, "mae_pct": None, "candles": 0}
    hi = max(_d(r[2]) for r in sel)
    lo = min(_d(r[3]) for r in sel)
    up, down = price_return_pct(entry, hi, "LONG"), price_return_pct(entry, lo, "LONG")
    if str(side).upper() == "SHORT":
        mfe, mae = -down, -up
    else:
        mfe, mae = up, down
    return {"mfe_pct": max(mfe, Decimal(0)), "mae_pct": min(mae, Decimal(0)), "candles": len(sel)}
