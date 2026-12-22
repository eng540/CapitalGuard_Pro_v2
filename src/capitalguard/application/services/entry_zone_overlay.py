"""Fetch candles (bounded provider calls) and run the three-zone model for a ranged recommendation.

Free/public provider only, the same one the replay uses. The call count is capped: the interval is chosen so the
window needs at most MAX_PAGES pages, coarser when the window is long. A coarser interval is stated in the result
(`interval`), and same-candle cases are counted, never guessed.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional, Sequence

from .entry_zones import simulate_zones, single_price_baselines, zone_levels

MAX_PAGES = 10
PAGE = 1000
COARSE = frozenset({"15m", "30m", "1h", "2h", "4h", "1d"})  # coarser than 5m: fills and state only, no headline R
_LADDER = (("1m", 1), ("5m", 5), ("15m", 15), ("1h", 60), ("4h", 240), ("1d", 1440))


SCALE_RATIO = 4.0  # first candle >= 4x above or <= 0.25x below the entry range: another price scale


def choose_interval(start: datetime, end: datetime) -> str:
    minutes = max(1, int((end - start).total_seconds() // 60) + 1)
    for name, step in _LADDER:
        if minutes / step <= MAX_PAGES * PAGE:
            return name
    return "1d"


def entry_high_from_metadata(receipt_metadata: Any, entry: Any, stop_loss: Any) -> Optional[str]:
    """The stated range's second price, taken from the receipt's own reading only when its entry and stop equal the
    stored signal's (same rule the duplicate path uses)."""
    try:
        first = dict(((receipt_metadata or {}).get("semantic_projection") or {}).get("canonical") or {})
        _stored_reading = dict(((receipt_metadata or {}).get("ai_routing") or {}).get("final_reading") or {})
        if len(first.get("entry_levels") or []) >= 2 or len(_stored_reading.get("entry_levels") or []) >= 2:
            return None  # weighted entry levels are not a zone (phase-10 defect ب)
        high = first.get("entry_high")
        if high in (None, ""):
            # same rule from the stored AI reading, so the stored record and the replay never disagree
            stored = dict(((receipt_metadata or {}).get("ai_routing") or {}).get("final_reading") or {})
            if stored.get("entry_high") in (None, ""):
                return None
            first, high = stored, stored.get("entry_high")
        if Decimal(str(first.get("entry"))) != Decimal(str(entry)) or Decimal(str(first.get("stop_loss"))) != Decimal(str(stop_loss)):
            return None
        return str(high)
    except Exception:
        return None


def compute_overlay(
    provider: Any,
    *,
    asset: str,
    market: Optional[str],
    side: str,
    entry: Any,
    entry_high: Any,
    stop_loss: Any,
    targets: Sequence[dict],
    decision_time: datetime,
    end_time: datetime,
    now: Optional[datetime] = None,
    candles: Optional[Sequence[Any]] = None,
    model: str = "THREE_ZONE",
    stop_close: Any = None,
) -> Optional[dict]:
    """None when the post has no usable range. Otherwise a JSON-safe dict: the model result, the one-price baselines
    and the resolution used. Provider errors give {"status": "UNAVAILABLE"} (never an exception)."""
    if model == "INDEPENDENT":
        from .entry_levels import entry_levels as _levels
        if len(_levels(entry, entry_high)) < 2:
            return None
    elif zone_levels(side, entry, entry_high) is None:
        return None
    now = now or datetime.now(timezone.utc)
    start = decision_time if decision_time.tzinfo else decision_time.replace(tzinfo=timezone.utc)
    end = min(end_time if end_time.tzinfo else end_time.replace(tzinfo=timezone.utc), now)
    if start >= end:
        return {"status": "NO_DATA"}
    cov = None
    gap_note = False
    if candles:
        # The replay's own candles: no extra fetch. The candle step and continuity are derived from the candles
        # themselves; a series that is not one contiguous step, or does not start at the decision time, is refetched.
        kept = sorted((c for c in candles if getattr(c, "open_time", None) is not None and start <= c.open_time <= end), key=lambda c: c.open_time)
        times = [c.open_time for c in kept]
        diffs = sorted(b - a for a, b in zip(times, times[1:]))
        step = diffs[len(diffs) // 2] if diffs else None
        if not kept or step is None or step <= timedelta(0) or any(d != step for d in diffs):
            return {"status": "NEEDS_FETCH"}
        if times[0] - start > step:
            gap_note = True  # the series starts later than the decision time
        minutes = int(step.total_seconds() // 60)
        interval = {1: "1m", 5: "5m", 15: "15m", 60: "1h", 240: "4h", 1440: "1d"}.get(minutes, f"{minutes}m")
        candles = kept
    else:
        interval = choose_interval(start, end)
        try:
            if hasattr(provider, "fetch_with_coverage"):
                candles, _endpoint, coverage = provider.fetch_with_coverage(asset=asset, market=market, interval=interval, start=start, end=end, limit=PAGE)
                cov = getattr(getattr(coverage, "status", None), "value", None)
            else:
                candles, _endpoint = provider.fetch(asset=asset, market=market, interval=interval, start=start, end=end, limit=PAGE)
        except Exception as exc:  # noqa: BLE001 - an overlay problem never breaks the replay item; only the type is logged
            logging.getLogger(__name__).warning("entry zones fetch failed: error_type=%s", type(exc).__name__)
            return {"status": "UNAVAILABLE"}
    # Only completed candles decide anything: the candle still forming (open_time + step is after now) carries a
    # partial high/low and must not produce a "target reached" or a fill. None completed since the post: no verdict.
    try:
        step_s = int(interval[:-1]) * {"m": 60, "h": 3600, "d": 86400}[interval[-1]]
    except (KeyError, ValueError, IndexError):
        step_s = 60
    if candles:
        candles = [c for c in candles if getattr(c, "open_time", None) is not None and c.open_time + timedelta(seconds=step_s) <= now]
        if not candles:
            return {"status": "NO_DATA", "reason": "NO_COMPLETE_CANDLE", "interval": interval}
    if not candles:
        return {"status": "NO_DATA", "interval": interval}
    # Scale guard: a first candle priced 4x or more above, or 0.25x or less below, the entry range is another scale
    # (a 10x/100x/1000x contract, a wrong symbol). A merely distant but plausible price (35-40%) still simulates.
    try:
        lo, hi = sorted((float(entry), float(entry_high)))
        first = float(getattr(candles[0], "open", None) or getattr(candles[0], "close"))
        if lo > 0 and (first / hi >= SCALE_RATIO or first / lo <= 1.0 / SCALE_RATIO):
            return {"status": "UNAVAILABLE", "reason": "SCALE_MISMATCH", "interval": interval}
    except (TypeError, ValueError, ZeroDivisionError) as exc:
        logging.getLogger(__name__).warning("zones scale guard skipped: error_type=%s", type(exc).__name__)
    if model == "INDEPENDENT":
        # Owner decision 57319353: independent levels, weights only if stated, no blended result.
        from .entry_levels import independent_levels
        res = independent_levels(side, entry, entry_high, candles, start)
        res["scenario_only"] = True
        res["official_denominator"] = False
        res["interval"] = interval
        res["coverage"] = cov
        res["approximate"] = bool(interval in COARSE or gap_note or (cov is not None and str(cov).upper() != "FULL"))
        return res
    if model == "EDGE_ORDER":
        # Owner decision 62228736 (register D27): the zone is ONE order at the first touched edge, result from the
        # edge price only. No three-zone tranches and no single-price baselines: the edge IS the result.
        from .entry_zones import zone_edge_order
        main = zone_edge_order(side, entry, entry_high, stop_loss, targets, candles, start, stop_close=stop_close, market=market)
        if main.get("status") != "OK":
            return main
        main["official_result"] = True  # D27 edge order is the result
        main["interval"] = interval
        main["coverage"] = cov
        approx = interval in COARSE or gap_note or (cov is not None and str(cov).upper() != "FULL")
        if approx:
            main["approximate"] = True
            for key in ("r_multiple", "realized_r", "pnl_points"):
                main[key] = None
        return main
    main = simulate_zones(side, entry, entry_high, stop_loss, targets, candles, start, stop_close=stop_close, market=market)
    if main.get("status") != "OK":
        return main
    main["scenario_only"] = True
    main["official_denominator"] = False
    main["interval"] = interval
    main["coverage"] = cov
    base = single_price_baselines(side, entry, entry_high, stop_loss, targets, candles, start)
    main["baselines"] = {k: {"zones_filled": v.get("zones_filled"), "state": v.get("state"), "r_multiple": v.get("r_multiple")} for k, v in base.items()}
    # No headline R when the data is not whole or the resolution is coarse: fills and state stay, the number does not.
    approx = interval in COARSE or gap_note or (cov is not None and str(cov).upper() != "FULL")
    if approx:
        main["approximate"] = True
        for key in ("r_multiple", "realized_r", "pnl_points"):
            main[key] = None
        for v in main["baselines"].values():
            v["r_multiple"] = None
    return main


def compare_entry_scenarios(
    *, side: str, entry: Any, entry_high: Any, stop_loss: Any, targets: Sequence[dict],
    candles: Sequence[Any], decision_time: datetime, evidence_end: datetime, interval: str,
    market: str, asset: str, coverage: str, stop_close: bool = False,
) -> dict:
    """One existing independent baseline per written edge/midpoint on the same verified series.

    This is a descriptive counterfactual, separate from EDGE_ORDER. It does not
    fetch, write a replay event, or include an unobserved scenario in the range.
    """
    from capitalguard.domain.coverage import interval_delta
    from .entry_zones import _d, split_is_stated

    unavailable = {"status": "UNVERIFIABLE", "scenarios": [], "r_range": None}
    side = str(side or "").upper()
    bounds = zone_levels(side, entry, entry_high)
    stop = _d(stop_loss)
    prices = [_d(target.get("price")) for target in targets]
    if (side not in {"LONG", "SHORT"} or not bounds or stop is None or not prices
            or any(price is None for price in prices) or stop_close):
        return {**unavailable, "reason": "UNSUPPORTED_TERMS"}
    high, low = bounds[0][1], bounds[-1][1]
    if (side == "LONG" and (stop >= low or min(prices) <= high)) or (side == "SHORT" and (stop <= high or max(prices) >= low)):
        return {**unavailable, "reason": "AMBIGUOUS_PRICE_GEOMETRY"}
    if str(coverage).upper() != "FULL" or interval not in {"1m", "3m", "5m"} or not market or not candles:
        return {**unavailable, "reason": "COMMON_EVIDENCE_UNAVAILABLE"}
    delta = interval_delta(interval)
    bars = sorted(
        (c for c in candles if decision_time <= c.open_time and c.open_time + delta <= evidence_end),
        key=lambda c: c.open_time,
    )
    if (not bars or bars[0].open_time - decision_time >= delta
            or any(b.open_time - a.open_time != delta for a, b in zip(bars, bars[1:]))
            or any(str(getattr(c, "asset", "")).upper() != str(asset).upper() or str(getattr(c, "market", "")).upper() != str(market).upper() for c in bars)):
        return {**unavailable, "reason": "COMMON_SERIES_GAP_OR_MISMATCH"}
    for bar in bars:
        vals = [_d(getattr(bar, name, None)) for name in ("open", "high", "low", "close")]
        if any(v is None or v <= 0 for v in vals) or not (vals[2] <= min(vals[0], vals[3]) <= max(vals[0], vals[3]) <= vals[1]):
            return {**unavailable, "reason": "INVALID_COMMON_CANDLE"}
    # The existing baseline's stop-first execution is useful descriptively but
    # cannot prove intra-candle sequence when both barriers are reachable.
    if any((c.low <= stop and c.high >= min(prices)) if side == "LONG"
           else (c.high >= stop and c.low <= max(prices)) for c in bars):
        return {**unavailable, "reason": "SAME_CANDLE_EXIT_ORDER"}
    allocation_ok = len(targets) == 1
    if len(targets) > 1 and split_is_stated(targets):
        shares = [_d(target.get("close_percent")) for target in targets]
        allocation_ok = all(x is not None and x > 0 for x in shares) and sum(shares) == 100
    cases = single_price_baselines(side, entry, entry_high, stop, targets, bars, decision_time)
    first = "UPPER" if _d(entry) == high else "LOWER"
    last = "LOWER" if first == "UPPER" else "UPPER"
    by_name = dict(bounds)
    rows = []
    numeric = []
    for label, key in zip(("FIRST", "MIDDLE", "LAST"), (first, "MIDDLE", last)):
        case = cases.get(key) or {}
        comparable = (case.get("status") == "OK" and case.get("state") in {"CLOSED_STOP", "CLOSED_TARGETS"}
                      and not case.get("ambiguous_same_candle") and not case.get("reference_unknown")
                      and allocation_ok)
        value = _d(case.get("r_multiple")) if comparable else None
        numeric.append(value)
        rows.append({"case": label, "price": str(by_name[key]), "state": case.get("state") or "UNVERIFIABLE",
                     "r_multiple": str(value) if value is not None else None})
    full_range = all(value is not None for value in numeric)
    return {
        "scenario_only": True, "official_denominator": False,
        "status": "OK" if full_range else "INCOMPLETE", "scenarios": rows, "interval": interval,
        "evidence_from": bars[0].open_time.isoformat(), "evidence_to": (bars[-1].open_time + delta).isoformat(),
        "r_range": {"low": str(min(numeric)), "high": str(max(numeric)), "basis": "COMMON_MIDPOINT_RISK"} if full_range else None,
    }
