"""Read-only Core projections for the recommendation chart. No lifecycle inference."""
from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation, localcontext

from capitalguard.domain.financial_metrics import planned_reward_risk, price_return_pct


def _number(raw, *, allow_zero=False):
    if type(raw) not in (str, int, float, Decimal) or len(str(raw)) > 96:
        return None
    try:
        value = Decimal(str(raw))
        if not value.is_finite() or not math.isfinite(float(value)) or (value and float(value) == 0):
            return None
        if value > 0 or (allow_zero and value == 0):
            return value
    except (InvalidOperation, ValueError, OverflowError):
        # Malformed chart inputs are unavailable; never turn them into zero prices.
        return None
    return None


def _display(value, *, places=None):
    if value is None:
        return None
    if places is not None:
        with localcontext() as ctx:
            ctx.prec = 640  # bounded by finite double-range input in _number
            value = round(value, places)
        if value == 0:
            return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def chart_plan(*, entry, stop, side, targets, events=(), entry_legs=None):
    """Reuse saved/validated values. Percentages are signed from the displayed entry.

    A guessed share would look like a committed allocation; absent legacy shares stay null.
    Events are copied from the caller's already-authorized recorded timeline only.
    """
    entry, stop = _number(entry), _number(stop)

    def level(kind, price, number=None, share=None, label=None):
        distance = price_return_pct(entry, price, side, strict=True) if entry is not None and price is not None else None
        ratio = (planned_reward_risk(entry, stop, price, side)
                 if kind == "target" and None not in (entry, stop, price) else None)
        return {
            "kind": kind, "number": number, "price": _display(price), "share_pct": _display(share),
            "label": label,
            "distance_pct": _display(distance, places=6), "reward_risk": _display(ratio, places=4),
        }

    if entry_legs:
        # Signed zone/weighted terms: every leg is a chart level with its
        # stated share; a zone shows both edges. Never one scalar alone.
        levels = []
        zone = len(entry_legs) == 1 and isinstance(entry_legs[0], dict) and entry_legs[0].get("price_to") is not None
        for index, leg in enumerate(entry_legs, 1):
            share = _number(leg.get("weight"), allow_zero=True) if isinstance(leg, dict) else None
            share = share if share is not None and share <= 100 else None
            levels.append(level("entry", _number(leg.get("price")) if isinstance(leg, dict) else None,
                                index, share,
                                label="zone_edge_1" if zone else f"entry_leg_{index}"))
            price_to = _number(leg.get("price_to")) if isinstance(leg, dict) else None
            if price_to is not None:
                levels.append(level("entry", price_to, index, share, label="zone_edge_2"))
        levels.append(level("stop", stop))
    else:
        levels = [level("entry", entry), level("stop", stop)]
    for index, raw in enumerate(targets if isinstance(targets, (list, tuple)) else (), 1):
        price = _number(raw.get("price") if isinstance(raw, dict) else raw)
        share = _number(raw.get("close_percent", raw.get("percent")), allow_zero=True) if isinstance(raw, dict) else None
        levels.append(level("target", price, index, share if share is not None and share <= 100 else None))
    return {"levels": levels, "events": list(events)}
