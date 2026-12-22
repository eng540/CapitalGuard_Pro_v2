"""Three-zone entry model for a ranged recommendation (2026-12-02).

Pure functions: no database, no network, no engine state. The simulator is not changed; this module is an overlay
computed from the same candles. Every result is labeled a simulation with equal weights (an assumption): the post
does not say the analyst split the position.

Model (LONG; SHORT is the mirror):
- Three levels: lower edge, midpoint, upper edge of the stated range, one third of the position each.
- Reference price P = open of the first candle at or after the decision time.
- Fill rule per level E (fill rule): E >= P fills at once at P (kind IMMEDIATE); otherwise the first candle
  with low <= E fills it, at E, or at the open when the candle opens below E (kind GAP_OPEN). A touch is the headline
  rule; `through_ticks` > 0 asks price to trade that far beyond the level (sensitivity row).
- One stop and the target ladder as posted. A candle checks fills first, then the stop (stop wins over anything else
  in the same candle, the entry+stop rule). A tranche never takes a target in the candle where it filled
  (same-candle entry+target is not guessed; it is counted in `ambiguous_same_candle`).
- Targets close the stated share of each tranche. Stop closes what is left of every filled tranche. Unfilled levels
  are cancelled when the stop or the last target is hit.
- R unit = planned risk of the FULL position at the middle level: |mid - stop|. Each tranche is scored in that unit,
  so a partly filled position shows a smaller exposure, not a better trade.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Any, Iterable, Optional, Sequence

# Strict rule: an entry counts only when price reaches it. Immediate execution of far-side levels is off; turn it on
# only by a recorded decision plus review.
IMMEDIATE_EXECUTION_ENABLED = False

MODEL_LABEL = "محاكاة، أوزان متساوية (افتراض)"
ZONE_NAMES = ("UPPER", "MIDDLE", "LOWER")  # placement order for display, upper edge first for a LONG


def _d(value: Any) -> Optional[Decimal]:
    try:
        out = Decimal(str(value))
    except Exception:
        return None
    return out if out.is_finite() else None


@dataclass
class _Tranche:
    name: str
    level: Decimal
    fill_price: Optional[Decimal] = None
    fill_time: Any = None
    fill_kind: Optional[str] = None
    fill_index: Optional[int] = None
    plan: Optional[dict] = None      # target index -> weight of this tranche (sums to 1), set at fill
    taken: set = field(default_factory=set)
    taken_parts: dict = field(default_factory=dict)  # target index -> fraction of this tranche actually exited
    remaining: Decimal = Decimal(1)  # fraction of this tranche still open
    realized: Decimal = Decimal(0)   # points per unit of tranche, weighted by the closed fractions
    exit_time: Any = None
    cancelled: bool = False


def zone_levels(side: str, entry: Any, entry_high: Any) -> Optional[list]:
    """[(name, level)] ordered upper edge, middle, lower edge by price (for SHORT the 'upper' name still means the
    higher price). None when the stated range is not usable."""
    a, b = _d(entry), _d(entry_high)
    if a is None or b is None or a <= 0 or b <= 0 or a == b:
        return None
    low, high = min(a, b), max(a, b)
    return [("UPPER", high), ("MIDDLE", (low + high) / 2), ("LOWER", low)]


# Owner 86489571 (2026-12-09, replacing D29): an unfilled pending order NEVER expires — continuous tracking,
# and the owner is asked weekly instead. No automatic ending exists anywhere.

def split_is_stated(targets: Sequence[dict]) -> bool:
    """True only when the close split is the post's own: one target, or every target carries pct_observed True.
    A missing marker means unknown provenance, never presumed stated (same rule as the AI routing record)."""
    rows = [t for t in (targets or []) if isinstance(t, dict)]
    if len(rows) == 1:
        return True
    return bool(rows) and all(t.get("pct_observed") is True for t in rows)


def _close_tf(value: Any) -> Optional[timedelta]:
    """A stated close-conditioned stop timeframe via the ONE Core normalizer
    (H1/H4/D1 and 1h/4h/1d alike); only a divisor of the UTC day up to 1d."""
    if isinstance(value, timedelta):
        return value if timedelta(0) < value <= timedelta(days=1) and timedelta(days=1) % value == timedelta(0) else None
    from capitalguard.application.services.stop_close_evidence import stop_close_seconds
    seconds = stop_close_seconds(value)
    return timedelta(seconds=seconds) if seconds else None


def _shares(targets: Sequence[dict]) -> list:
    """Target shares as fractions, exactly as written — never normalized.

    Owner decisions 2026-12-22: a partial stated split keeps its remainder
    declared; the share of a target already passed at publication is not
    redistributed to the rest. Unknown (None) is not zero: a partly-known
    split blocks money downstream (see _shares_status), it is never
    completed locally. No stated split at all keeps the labeled equal-split
    scenario; a single target closes the whole position."""
    rows = list(targets or [])
    if len(rows) == 1:
        v = _d(rows[0].get("close_percent"))
        return [v / 100 if v is not None and v > 0 else Decimal(1)]
    raw = [_d(t.get("close_percent")) for t in rows]
    if _unstated_default(rows, raw):
        return [Decimal(1) / Decimal(len(raw))] * len(raw) if raw else []
    return [(v / 100 if v is not None and v > 0 else Decimal(0)) for v in raw]


def _unstated_default(rows, raw) -> bool:
    """No stated split: all absent, or the parser default [0, ..., 100]
    with no observed share — never a stated 100% on the last target."""
    if all(v is None or v == 0 for v in raw):
        return True
    trivial = bool(raw) and all(v == 0 for v in raw[:-1]) and raw[-1] == 100
    return trivial and not split_is_stated(rows)


def _shares_status(targets: Sequence[dict]) -> str:
    rows = list(targets or [])
    if len(rows) <= 1:
        return "SINGLE_TARGET"
    raw = [_d(t.get("close_percent")) for t in rows]
    if _unstated_default(rows, raw):
        return "EQUAL_SCENARIO"
    if any(v is None or v <= 0 for v in raw):
        return "INCOMPLETE_BINDING"
    total = sum(raw)
    if total > 100:
        return "OVER_100"
    return "COMPLETE" if total == 100 else "PARTIAL_DECLARED"


def simulate_zones(
    side: str,
    entry: Any,
    entry_high: Any,
    stop_loss: Any,
    targets: Sequence[dict],
    candles: Iterable[Any],
    decision_time: Any,
    *,
    through_ticks: Decimal = Decimal(0),
    tick_size: Decimal = Decimal("0.1"),
    fee_bps: Decimal = Decimal(0),
    levels_override: Optional[list] = None,
    r_unit_override: Optional[Decimal] = None,
    edge_price_only: bool = False,
    stop_close: Any = None,
    market: Any = None,
) -> dict:
    """Run the three-zone model. Candles need open_time, open, high, low, close. Returns a plain dict (JSON-safe)."""
    is_long = str(side or "").upper().startswith("LONG")
    if not is_long and not str(side or "").upper().startswith("SHORT"):
        return {"status": "UNUSABLE", "reason": "side"}
    levels = levels_override or zone_levels(side, entry, entry_high)
    stop = _d(stop_loss)
    tlist = [t for t in (targets or []) if isinstance(t, dict)]
    tvals = [(_d(t.get("price")), s) for t, s in zip(tlist, _shares(tlist))]
    if levels is None or stop is None or not tvals or any(p is None for p, _ in tvals):
        return {"status": "UNUSABLE", "reason": "levels"}
    mid = levels[1][1]
    r_unit = r_unit_override if r_unit_override is not None else abs(mid - stop)
    if r_unit <= 0 or (is_long and stop >= levels[2][1]) or (not is_long and stop <= levels[0][1]):
        return {"status": "UNUSABLE", "reason": "stop_inside_range"}
    if levels_override is None and any((p <= levels[0][1]) if is_long else (p >= levels[2][1]) for p, _ in tvals):
        return {"status": "UNUSABLE", "reason": "target_inside_range"}
    stated = split_is_stated(tlist)
    sign = Decimal(1) if is_long else Decimal(-1)
    slack = through_ticks * tick_size
    third = Decimal(1) / Decimal(3)

    ordered = sorted(
        (c for c in candles if _d(getattr(c, "open", None)) is not None and getattr(c, "open_time", None) is not None
         and c.open_time >= decision_time),
        key=lambda c: c.open_time,
    )
    if not ordered:
        return {"status": "NO_DATA", "label": MODEL_LABEL}
    ref = _d(ordered[0].open)
    # Same validity window as the replay: the reference is only the first candle's open when that candle starts within
    # max(2 candle steps, 2 minutes) of the decision; otherwise it is unknown and entries are judged by containment.
    _opens = sorted({c.open_time for c in ordered})
    _gaps = [b - a for a, b in zip(_opens, _opens[1:]) if b > a]
    _step = min(_gaps) if _gaps else timedelta(minutes=1)   # same helper rule as the replay: smallest gap
    if ordered[0].open_time > decision_time + max(_step * 2, timedelta(minutes=2)):
        ref = None
    # Owner decision 4: a target already passed at the publication reference
    # is excluded — it neither cancels the zone nor earns anything, and the
    # remaining shares stay exactly as written (no normalization). Only a
    # valid target reached after publication, before any fill, cancels.
    exceeded = [bool(ref is not None and ((ref >= price) if is_long else (ref <= price)))
                for price, _share in tvals]
    shares_status = _shares_status(tlist)
    shares_money_blocked = shares_status in {"INCOMPLETE_BINDING", "OVER_100"}
    tr = [_Tranche(n, lv) for n, lv in levels]
    touched = list(exceeded)             # passed-at-publication targets are out of the plan
    ambiguous = 0
    missed = False
    cancel_info = None
    gap_no_entry = False
    gap_info = None
    stop_hit_at = None
    stop_verified_at = None
    stop_exit_price = None
    close_cancel = None
    close_tf = _close_tf(stop_close)
    if stop_close not in (None, "", False) and close_tf is None:
        # A stated close condition we cannot resolve is declared inability,
        # never a silent plain-touch stop.
        return {"status": "UNUSABLE", "reason": "stop_close_unresolved", "label": MODEL_LABEL}
    last_target_at = None
    last_close = None
    def plan_for_fill() -> dict:
        rest = [i for i in range(len(tvals)) if not touched[i]]
        if any(exceeded) or shares_status not in {"COMPLETE", "EQUAL_SCENARIO"}:
            # Written shares execute exactly as written: a passed target's
            # share and a partial split's unallocated remainder (25+25
            # leaves half open) are never redistributed/normalized onto
            # the remaining targets. Only a complete stated split (or the
            # labeled equal scenario) re-plans a late tranche over the
            # targets that remain.
            return {i: tvals[i][1] for i in rest}
        # Existing tranche semantics: a target legitimately hit while only
        # some tranches were filled leaves a late tranche planning over the
        # remaining targets alone.
        tot = sum((tvals[i][1] for i in rest), Decimal(0))
        if not rest:
            return {}
        if tot <= 0:
            return {rest[-1]: Decimal(1)}
        return {i: tvals[i][1] / tot for i in rest}

    for idx, c in enumerate(ordered):
        o, hi, lo, cl = _d(c.open), _d(c.high), _d(c.low), _d(c.close)
        if None in (o, hi, lo, cl):
            continue
        last_close = cl
        gap_through_stop = (o <= stop) if is_long else (o >= stop)
        # 1) fills. A candle that opens beyond a TOUCH stop gives no entry: the stop wins (rule).
        # A close-conditioned stop (CG-A13) is not triggered by a touch/open beyond it, so fills proceed.
        if not gap_through_stop or close_tf is not None:
            for t in tr:
                if t.fill_price is not None or t.cancelled:
                    continue
                # Same rule as the replay engine (one decision): a level
                # fills only when price reaches it. A limit level (LONG below / SHORT above the reference) needs price
                # to come down / up to it; a far-side level waits for price to travel to it. A candle that opens
                # beyond the level fills at its open (GAP_OPEN). Immediate execution is off unless the flag is on.
                far = (ref is not None) and ((t.level >= ref) if is_long else (t.level <= ref))
                if IMMEDIATE_EXECUTION_ENABLED and far and idx == 0:
                    t.fill_price, t.fill_kind = ref, "IMMEDIATE"
                elif ref is None:
                    if lo <= t.level <= hi:
                        # unknown reference: the open says nothing about which side the market was on, so fill at
                        # the entry itself (conservative), never at the open
                        t.fill_price, t.fill_kind = t.level, "TOUCH"
                elif is_long:
                    reached = (hi >= t.level + slack) if far else (lo <= t.level - slack)
                    if reached:
                        gap = (o > t.level + slack) if far else (o < t.level - slack)
                        # edge_price_only (owner 62228736): the one-order zone model scores from the edge price only,
                        # even when the candle opens beyond it; the kind still records the gap.
                        px = t.level if (edge_price_only or not gap) else o
                        t.fill_price, t.fill_kind = px, ("GAP_OPEN" if gap else "TOUCH")
                else:
                    reached = (lo <= t.level - slack) if far else (hi >= t.level + slack)
                    if reached:
                        gap = (o < t.level - slack) if far else (o > t.level + slack)
                        px = t.level if (edge_price_only or not gap) else o
                        t.fill_price, t.fill_kind = px, ("GAP_OPEN" if gap else "TOUCH")
                if t.fill_price is not None:
                    t.fill_time, t.fill_index = c.open_time, idx
                    t.plan = plan_for_fill()
        filled = [t for t in tr if t.fill_price is not None]
        # 2) stop first (touch stop). A candle that opens beyond the stop exits at the open
        # (worse than the stop), never better — CG-A04, same rule as the replay engine.
        stop_touch = close_tf is None and (gap_through_stop or ((lo <= stop) if is_long else (hi >= stop)))
        if stop_touch and filled:
            exit_price = (min(stop, o) if is_long else max(stop, o)) if gap_through_stop else stop
            stop_exit_price = exit_price
            for t in filled:
                if t.remaining > 0:
                    t.realized += t.remaining * sign * (exit_price - t.fill_price)
                    t.remaining, t.exit_time = Decimal(0), c.open_time
            for t in tr:
                if t.fill_price is None:
                    t.cancelled = True
            stop_hit_at = c.open_time
            break
        if stop_touch and not filled:
            # price reached the stop before any zone filled: nothing was entered, nothing to cancel later
            for t in tr:
                t.cancelled = True
            if gap_through_stop:
                gap_no_entry = True
                gap_info = (idx, o, c.open_time)
            break
        # 3) targets, per (tranche, target). A tranche never takes a target in the candle where it filled; it keeps the
        # target in its plan and takes it when price reaches it again in a later candle.
        hit_now = [i for i, (price, _) in enumerate(tvals)
                   if not exceeded[i] and ((hi >= price) if is_long else (lo <= price))]
        if hit_now and not filled:
            # A valid target reached after publication, before any zone
            # filled: the move is missed and the zone is cancelled, named by
            # target, time and market. (A passed-at-publication target is
            # excluded above and never cancels.)
            for t in tr:
                t.cancelled = True
            missed = True
            _i = hit_now[0]
            cancel_info = {
                "reason": "TARGET_BEFORE_ENTRY",
                "target": f"TP{_i + 1}",
                "target_index": _i + 1,
                "target_price": str(tvals[_i][0]),
                "time": c.open_time.isoformat() if hasattr(c.open_time, "isoformat") else None,
                "market": str(market) if market else None,
            }
            break
        for i in hit_now:
            price = tvals[i][0]
            for t in filled:
                if t.fill_index == idx:
                    ambiguous += 1
                    continue
                w = (t.plan or {}).get(i)
                if not w or i in t.taken or t.remaining <= 0:
                    continue
                part = min(w, t.remaining)
                # CG-A04: a candle opening beyond the target exits at its open, same gap rule as the stop.
                exit_px = (max(price, o) if is_long else min(price, o)) if ((o > price) if is_long else (o < price)) else price
                t.realized += part * sign * (exit_px - t.fill_price)
                t.remaining -= part
                t.taken.add(i)
                t.taken_parts[i] = t.taken_parts.get(i, Decimal(0)) + part
                if t.remaining <= Decimal("1e-12"):
                    t.remaining, t.exit_time = Decimal(0), c.open_time
            touched[i] = True
        if close_tf is not None:
            # CG-A13: targets inside the candle come first; the stop fires only on the candle that
            # CLOSES a tf boundary (UTC) beyond the stop, at that actual close — as written.
            closes_at = c.open_time + _step
            try:
                boundary = int(closes_at.timestamp()) % int(close_tf.total_seconds()) == 0
            except Exception:
                boundary = False
            if boundary and ((cl <= stop) if is_long else (cl >= stop)):
                if filled and any(t.remaining > 0 for t in filled):
                    stop_exit_price = cl
                    stop_verified_at = closes_at  # verification at the close boundary, not candle open
                    for t in filled:
                        if t.remaining > 0:
                            t.realized += t.remaining * sign * (cl - t.fill_price)
                            t.remaining, t.exit_time = Decimal(0), c.open_time
                    for t in tr:
                        if t.fill_price is None:
                            t.cancelled = True
                    stop_hit_at = c.open_time
                    break
                if not filled:
                    # the stated close condition met before any fill: the plan is invalidated, no entry
                    # after. This is a CLOSE cancel, not an opening gap: keep its price/time separate.
                    for t in tr:
                        t.cancelled = True
                    close_cancel = (cl, closes_at)  # condition met at the tf close, not the candle open
                    break
        if all(touched):
            if last_target_at is None:
                last_target_at = c.open_time
                for t in tr:
                    if t.fill_price is None:
                        t.cancelled = True  # unfilled zones end with the last target
            if all(t.remaining <= Decimal("1e-12") for t in filled):
                break

    all_exceeded = bool(tvals) and all(exceeded)
    if all_exceeded:
        for t in tr:
            if t.fill_price is None:
                t.cancelled = True
    filled = [t for t in tr if t.fill_price is not None]
    n = len(filled)
    open_left = sum((t.remaining for t in filled), Decimal(0))
    unrealized = Decimal(0)
    if open_left > 0 and last_close is not None:
        for t in filled:
            unrealized += t.remaining * sign * (last_close - t.fill_price)
    pnl_points = sum((t.realized for t in filled), Decimal(0)) * third
    fees = Decimal(0)
    if fee_bps and filled:
        fees += sum((t.fill_price * third for t in filled), Decimal(0)) * fee_bps / Decimal(10000) * 2  # entry + exit leg (approx)
    pnl_total = pnl_points + unrealized * third - fees
    avg = (sum((t.fill_price for t in filled), Decimal(0)) / n) if n else None
    fully_closed = open_left <= Decimal("1e-12")
    if all_exceeded and not filled:
        state = "ALL_TARGETS_PASSED_AT_PUBLICATION"
    elif n == 0:
        state = "MISSED" if missed else "NOT_ENTERED"
    elif stop_hit_at is not None:
        state = "CLOSED_STOP"
    elif last_target_at is not None and fully_closed:
        state = "CLOSED_TARGETS"
    else:
        state = "ACTIVE"
    show_r = bool(n) and fully_closed and not shares_money_blocked
    show_realized = bool(n) and not shares_money_blocked
    residual_share = max(Decimal(0), Decimal(1) - sum(
        (share for i, (_price, share) in enumerate(tvals) if not exceeded[i]), Decimal(0)))
    q = Decimal("0.0001")
    return {
        "status": "OK",
        "label": MODEL_LABEL,
        "zones_filled": n,
        "zones_total": 3,
        "state": state,
        "reference_price": str(ref) if ref is not None else None,
        "reference_unknown": ref is None,
        "average_entry": str(avg) if avg is not None else None,
        "r_unit_points": str(r_unit),
        "split_stated": stated,
        "r_multiple": str((pnl_total / r_unit).quantize(q)) if show_r else None,
        "realized_r": str((pnl_points / r_unit).quantize(q)) if show_realized else None,
        "pnl_points": str(pnl_total.quantize(q)) if show_r else None,
        "open_fraction": str((open_left * third).quantize(q)) if n else None,
        "ambiguous_same_candle": ambiguous,
        "missed_before_entry": missed,
        "cancelled_by": cancel_info,
        "exceeded_targets": [{"target": f"TP{i + 1}", "target_index": i + 1,
                              "price": str(tvals[i][0]),
                              "share_pct": str(tvals[i][1] * 100),
                              "reason": "PASSED_AT_PUBLICATION"}
                             for i in range(len(tvals)) if exceeded[i]],
        "shares_status": shares_status,
        "shares_money_blocked": shares_money_blocked,
        "target_shares_pct": [str(share * 100) for _price, share in tvals],
        "target_executed_pct": [str((sum((t.taken_parts.get(i, Decimal(0)) for t in filled), Decimal(0)) * third * 100).quantize(Decimal("0.01")))
                                for i in range(len(tvals))],
        "residual_pct": str((residual_share * 100).quantize(Decimal("0.01"))),
        "market": str(market) if market else None,
        "gap_through_stop_no_entry": gap_no_entry,
        "gap_candle_index": gap_info[0] if gap_info else None,
        "gap_open_price": str(gap_info[1]) if gap_info else None,
        "gap_time": gap_info[2].isoformat() if gap_info and hasattr(gap_info[2], "isoformat") else None,
        "stop_time": stop_hit_at.isoformat() if stop_hit_at is not None and hasattr(stop_hit_at, "isoformat") else None,
        "stop_close": (f"{int(close_tf.total_seconds() // 86400)}d" if close_tf and close_tf >= timedelta(days=1)
                       else f"{int(close_tf.total_seconds() // 3600)}h" if close_tf and close_tf >= timedelta(hours=1)
                       else f"{int(close_tf.total_seconds() // 60)}m" if close_tf else None),
        "stop_exit_price": str(stop_exit_price) if stop_exit_price is not None else None,
        "stop_close_evidence": (
            __import__("capitalguard.application.services.stop_close_evidence", fromlist=["stop_close_evidence"]).stop_close_evidence(
                stop_close, side, stop,
                verified_at=stop_verified_at or (close_cancel[1] if close_cancel else None),
                exit_price=stop_exit_price if stop_exit_price is not None else (close_cancel[0] if close_cancel else None))
            if close_tf is not None else None),
        "close_stop_cancel": ({"price": str(close_cancel[0]),
                               "time": close_cancel[1].isoformat() if hasattr(close_cancel[1], "isoformat") else None}
                              if close_cancel else None),
        "costs_included": False,
        "costs_label_ar": "قبل الرسوم والتمويل والانزلاق — لم تُحتسب",
        "zones": [
            {
                "zone": t.name,
                "level": str(t.level),
                "state": "FILLED" if t.fill_price is not None else ("CANCELLED" if t.cancelled else "UNTOUCHED"),
                "fill_price": str(t.fill_price) if t.fill_price is not None else None,
                "fill_time": t.fill_time.isoformat() if t.fill_time is not None and hasattr(t.fill_time, "isoformat") else None,
                "kind": t.fill_kind,
                "cancel_reason": (None if t.fill_price is not None or not t.cancelled else (
                    "CLOSE_STOP" if close_cancel else "GAP_STOP" if gap_no_entry else "MISSED" if missed
                    else "STOP" if stop_hit_at is not None else "END")),
            }
            for t in tr
        ],
        "through_ticks": str(through_ticks),
        # Temporal truth of an ACTIVE state: it is active only as of the
        # last candle actually simulated, never a timeless "now".
        "evidence_to": ordered[-1].open_time.isoformat() if ordered else None,
    }


ONE_ORDER_LABEL = "محاكاة: المنطقة أمر واحد، التنفيذ عند أول حافة تُلمس والنتيجة من سعر الحافة"


def zone_edge_order(side: str, entry: Any, entry_high: Any, stop_loss: Any, targets: Sequence[dict],
                    candles: Iterable[Any], decision_time: Any, *, stop_close: Any = None,
                    market: Any = None) -> dict:
    """Owner decision 62228736 (2026-12-05, register D27; current, revisable): a stated entry zone is ONE order. It
    fills at the first edge the price touches and the financial result is computed from that edge price only.
    Implemented on simulate_zones with the whole position at the chosen edge (three identical levels keep the tranche
    math intact; the result is collapsed back to one order). Edge choice: the edge nearest the reference price (the
    side the price approaches from). Reference unknown: LONG takes the upper edge, SHORT the lower (the worse edge).
    Multi-entry plans stay single-entry for now (G2 deferred by the same decision)."""
    is_long = str(side or "").upper().startswith("LONG")
    if not is_long and not str(side or "").upper().startswith("SHORT"):
        return {"status": "UNUSABLE", "reason": "side"}
    lv = zone_levels(side, entry, entry_high)
    if lv is None:
        return {"status": "UNUSABLE", "reason": "levels"}
    low, high = lv[2][1], lv[0][1]
    mid = (low + high) / 2
    stop = _d(stop_loss)
    if stop is None:
        return {"status": "UNUSABLE", "reason": "levels"}
    cl = sorted((c for c in (candles or []) if getattr(c, "open_time", None) is not None and c.open_time >= decision_time),
                key=lambda c: c.open_time)
    # Same reference rule as simulate_zones: the first candle's open, only when that candle starts within
    # max(2 candle steps, 2 minutes) of the decision time; otherwise the approach side is unknown.
    ref = None
    if cl and _d(getattr(cl[0], "open", None)) is not None:
        _opens = sorted({c.open_time for c in cl})
        _gaps = [b - a for a, b in zip(_opens, _opens[1:]) if b > a]
        _step = min(_gaps) if _gaps else timedelta(minutes=1)
        if cl[0].open_time <= decision_time + max(_step * 2, timedelta(minutes=2)):
            ref = _d(cl[0].open)
    if ref is None:
        edge = high if is_long else low
    elif is_long:
        edge = low if ref < mid else high
    else:
        edge = high if ref > mid else low
    out = simulate_zones(side, edge, edge, stop_loss, targets, cl, decision_time,
                         r_unit_override=abs(edge - stop),
                         levels_override=[("EDGE", edge), ("EDGE", edge), ("EDGE", edge)],
                         edge_price_only=True, stop_close=stop_close, market=market)
    out["mode"] = "EDGE_ORDER"
    if out.get("status") != "OK":
        return out
    out["label"] = ONE_ORDER_LABEL
    out["edge"] = str(edge)
    out["zone_low"] = str(low)
    out["zone_high"] = str(high)
    out["zones_total"] = 1
    out["zones_filled"] = 1 if out.get("zones_filled") else 0
    out["zones"] = (out.get("zones") or [])[:1]  # three identical tranches collapse into the one order
    return out


def single_price_baselines(side: str, entry: Any, entry_high: Any, stop_loss: Any, targets: Sequence[dict],
                           candles: Iterable[Any], decision_time: Any) -> dict:
    """Same posts, one price instead of three: upper edge, middle, lower edge, each with the whole position at that
    one level, scored in the SAME R unit as the three-zone result (full-position risk at the middle level)."""
    levels = zone_levels(side, entry, entry_high)
    stop = _d(stop_loss)
    if levels is None or stop is None:
        return {}
    r_unit = abs(levels[1][1] - stop)
    cl = list(candles)
    out = {}
    for name, lv in levels:
        out[name] = simulate_zones(side, lv, lv, stop_loss, targets, cl, decision_time, r_unit_override=r_unit,
                                   levels_override=[("UPPER", lv), ("MIDDLE", lv), ("LOWER", lv)])
    return out
