"""Evidence-only target measurement inside the historical replay pipeline.

This uses the existing candle, entry-fill and directional target rules. It does
not materialize a signal or write lifecycle events, performance or ranking.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, Sequence

from capitalguard.domain.coverage import interval_delta
from .historical_market_replay_service import HistoricalMarketReplayService, entry_fill_decision


@dataclass(frozen=True)
class TargetTerm:
    """One source-verified absolute price or unleveraged price-move percentage."""

    unit: str
    value: Decimal


def _positive(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        price = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return price if price.is_finite() and price > 0 and -30 <= price.adjusted() <= 30 else None


def target_price_from_entered_price(fill, side: str, target: TargetTerm) -> Decimal | None:
    """Project an explicit distance from actual entry, never from stop or leverage."""
    entered, amount = _positive(fill), _positive(target.value)
    if entered is None or amount is None or side not in ("LONG", "SHORT"):
        return None
    with localcontext() as ctx:
        ctx.prec = 50
        if target.unit == "PRICE":
            result = amount
        elif target.unit == "PRICE_MOVE_PCT":
            part = amount / Decimal(100)
            result = entered * (1 + part if side == "LONG" else 1 - part)
        else:
            return None
        if _positive(result) is None or (result <= entered if side == "LONG" else result >= entered):
            return None
        return result


def measure_targets_without_stop(
    *, asset: str, market: str, side: str, planned_entry: Decimal, targets: Sequence[TargetTerm],
    decision_time: datetime, replay_end: datetime, evidence_as_of: datetime,
    interval: str, coverage: str, candles: Sequence[Any],
) -> dict:
    """Show target facts supported by the same ordered, closed evidence window.

    A touched entry and target on the same candle may not be given an order; an
    opening fill or a later closed candle can prove the target. The result never
    says that an unseen target missed, a full signal won, or risk was zero.
    """
    base = {"mode": "TARGET_ONLY", "risk": None, "included_in_full_hit": False, "targets": []}
    if (side not in ("LONG", "SHORT") or not asset or not market or _positive(planned_entry) is None
            or not targets or len(targets) > 16 or not all(isinstance(t, TargetTerm) for t in targets)):
        return {**base, "status": "UNVERIFIABLE", "reason": "INVALID_TARGET_TERMS"}
    if (interval not in ("1m", "3m", "5m") or coverage != "FULL"
            or not all(t.tzinfo is not None for t in (decision_time, replay_end, evidence_as_of))):
        return {**base, "status": "UNVERIFIABLE", "reason": "INCOMPLETE_WINDOW"}
    delta = interval_delta(interval)
    cutoff = min(replay_end, evidence_as_of)
    bars = []
    for candle in candles:
        instant = getattr(candle, "open_time", None)
        if instant is None or instant.tzinfo is None:
            return {**base, "status": "UNVERIFIABLE", "reason": "UNVERIFIED_TIMESTAMP"}
        if instant < decision_time or instant + delta > cutoff:
            continue
        if str(getattr(candle, "asset", "")).upper() != asset.upper() or str(getattr(candle, "market", "")).upper() != market.upper():
            return {**base, "status": "UNVERIFIABLE", "reason": "MIXED_MARKET_BASIS"}
        o, hi, lo, close = [_positive(getattr(candle, name, None)) for name in ("open", "high", "low", "close")]
        if None in (o, hi, lo, close) or not (lo <= min(o, close) <= max(o, close) <= hi):
            return {**base, "status": "UNVERIFIABLE", "reason": "INVALID_CANDLE"}
        bars.append(candle)
    bars.sort(key=lambda c: c.open_time)
    if (not bars or bars[0].open_time - decision_time >= delta or cutoff - (bars[-1].open_time + delta) >= delta
            or any(b.open_time - a.open_time != delta for a, b in zip(bars, bars[1:]))):
        return {**base, "status": "UNVERIFIABLE", "reason": "WINDOW_GAP_OR_NO_CLOSED_CANDLE"}
    base.update(evidence_from=bars[0].open_time.isoformat(), evidence_to=(bars[-1].open_time + delta).isoformat())
    planned_entry = _positive(planned_entry)
    ref = _positive(bars[0].open)
    fill = None
    prices = []
    witnessed = [None] * len(targets)
    ambiguous = [False] * len(targets)
    for i, bar in enumerate(bars):
        began_at_open = False
        if fill is None:
            candidate = entry_fill_decision(side, planned_entry, ref, bar, is_decision_candle=i == 0)
            if not candidate:
                continue
            fill = (candidate[0], _positive(candidate[1]), bar.open_time)
            prices = [target_price_from_entered_price(fill[1], side, term) for term in targets]
            began_at_open = fill[0] in ("GAP_OPEN", "IMMEDIATE")
        else:
            began_at_open = True  # the fill was already observed in an earlier candle
        for index, price in enumerate(prices):
            if price is None or witnessed[index] is not None or not HistoricalMarketReplayService._candle_target_hit(side, bar, price):
                continue
            if began_at_open:
                witnessed[index] = bar.open_time.isoformat()
            else:
                ambiguous[index] = True
    if fill is None:
        return {**base, "status": "ENTRY_NOT_OBSERVED"}
    rows = []
    for index, (term, price, when, unsure) in enumerate(zip(targets, prices, witnessed, ambiguous), 1):
        rows.append({"index": index, "unit": term.unit, "price": format(price, "f") if price is not None else None,
                     "status": ("INVALID_FOR_VERIFIED_FILL" if price is None else "OBSERVED" if when else
                                "ORDER_UNVERIFIABLE" if unsure else "NOT_OBSERVED_IN_WINDOW"),
                     "observed_candle_open": when, "earlier_same_bar_uncertain": unsure})
    return {**base, "status": "MEASURED", "entry_price": format(fill[1], "f"), "entry_candle_open": fill[2].isoformat(), "targets": rows}


def prove_stopped_relative_basis(*, terms: dict, candles: Sequence[Any], decision_time: datetime,
                                 replay_end: datetime, evidence_as_of: datetime, interval: str, coverage: str) -> dict | None:
    """Choose a proved relative price basis off the *same* candles the G6 writer will see.

    No price is materialized for a stop reached before activation or ambiguous
    entry/stop/target ordering in the entry candle.
    """
    if terms.get("stop_state") != "STATED" or len(terms.get("targets") or []) != 1:
        return None
    term = terms["targets"][0]
    if term.get("unit") != "PRICE_MOVE_PCT":
        return None
    stop = _positive(terms.get("stop_loss"))
    if stop is None:
        return None
    target = TargetTerm("PRICE_MOVE_PCT", _positive(term.get("value")))
    try:
        observation = measure_targets_without_stop(
            asset=terms["asset"], market=terms["market"], side=terms["side"], planned_entry=terms["entry"],
            targets=[target], decision_time=decision_time, replay_end=replay_end, evidence_as_of=evidence_as_of,
            interval=interval, coverage=coverage, candles=candles,
        )
    except (TypeError, ValueError, ArithmeticError):
        return None
    if observation.get("status") != "MEASURED":
        return None
    fill = _positive(observation.get("entry_price"))
    if fill is None or (fill <= stop if terms["side"] == "LONG" else fill >= stop):
        return None
    derived = target_price_from_entered_price(fill, terms["side"], target)
    if derived is None:
        return None
    # Require stop and target geometry to remain valid in the existing strict
    # plan schema. Extreme gap conversions inside the original planned-entry
    # band are unserved, not normalized back to the written entry.
    entry = _positive(terms["entry"])
    if (derived <= entry) if terms["side"] == "LONG" else (derived >= entry):
        return None
    side = terms["side"]
    fill_bar = observation["entry_candle_open"]
    for bar in sorted(candles, key=lambda bar: bar.open_time):
        if bar.open_time < decision_time:
            continue
        crosses_stop = HistoricalMarketReplayService._candle_stop_hit(side, bar, stop)
        if crosses_stop:
            return None  # prior or same-bar stop needs a stronger basis; do not guess order
        if bar.open_time.isoformat() == fill_bar:
            if observation["targets"][0].get("earlier_same_bar_uncertain"):
                return None
            return {"version": "VERIFIED_ENTRY_PERCENT_V1", "entry_price": format(fill, "f"),
                    "entry_candle_open": fill_bar, "distance_pct": format(target.value, "f"),
                    "effective_target": format(derived, "f"), "interval": interval, "study_end": replay_end.isoformat()}
    return None
