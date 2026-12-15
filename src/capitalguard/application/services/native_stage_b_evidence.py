"""Isolated Stage B evidence rules. No intake, lifecycle, storage or runtime imports."""
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from capitalguard.application.services.native_stage_b_recovery import (
    StageBPoint, StageBSeries, verify_stage_b_continuity,
)


@dataclass(frozen=True)
class _BreakoutTradePoint:
    """A venue point observation, never an OHLC, replay window or synthetic tick."""

    source: str
    market: str
    symbol: str
    price_type: str
    sequence: int
    venue_ts_ms: int
    price: Decimal


def _has_native_breakout_cross_without_touch(
    before: _BreakoutTradePoint,
    after: _BreakoutTradePoint,
    *,
    symbol: str,
    market: str,
    source: str,
    eligible_at_ms: int,
    side: str,
    entry: Decimal,
    order_kind: str,
) -> bool:
    """Decide only what the evidence proves; placement, prices and exact touch are separate.

    The caller must bind the new recommendation to an explicit order kind,
    its approved source and eligibility anchor, and actual venue point trades.
    A crossing proves a direction and sequence, not a fill at the observed price.
    """
    source_markets = {"binance-um-futures-aggtrade": "Futures", "binance-spot-aggtrade": "Spot"}
    if (order_kind != "BREAKOUT" or side not in ("LONG", "SHORT") or not symbol
            or source not in source_markets or source_markets[source] != market
            or type(eligible_at_ms) is not int or eligible_at_ms <= 0
            or not isinstance(entry, Decimal) or not entry.is_finite() or entry <= 0):
        return False
    for point in (before, after):
        if ((point.source, point.market, point.symbol, point.price_type) != (source, market, symbol, "TRADE")
                or type(point.sequence) is not int or point.sequence < 0
                or type(point.venue_ts_ms) is not int or point.venue_ts_ms < eligible_at_ms
                or not isinstance(point.price, Decimal) or not point.price.is_finite() or point.price <= 0):
            return False
    if after.sequence != before.sequence + 1 or after.venue_ts_ms < before.venue_ts_ms:
        return False
    return _strict_cross(before.price, after.price, entry, side)


def _strict_cross(before: Decimal, after: Decimal, entry: Decimal, side: str) -> bool:
    return (side == "LONG" and before < entry < after) or (side == "SHORT" and before > entry > after)


@dataclass(frozen=True)
class StageBEntryEvidence:
    observation: StageBPoint
    written_price: Decimal
    exact_touch: bool


def find_stage_b_entry_evidence(
    *,
    series: StageBSeries,
    eligible_at_ms: int | None,
    after: int,
    through: int,
    points: tuple[StageBPoint, ...],
    side: str,
    entry: Decimal,
    order_kind: str,
) -> StageBEntryEvidence | None:
    """Find the first entry evidence in a complete, already bound interval.

    `after` must be the original validated cut or an independently attested
    empty-prefix boundary. Never pass a progress checkpoint as the cut. The
    caller must separately approve the market source and point representation.
    This result is not an activation decision: in particular, LIMIT can still
    be invalidated by separately proven pre-entry stop order. No effects here.
    """
    if (order_kind not in ("BREAKOUT", "LIMIT") or side not in ("LONG", "SHORT")
            or not isinstance(series, StageBSeries) or series.price_type != "TRADE"
            or not isinstance(entry, Decimal) or not entry.is_finite() or entry <= 0):
        return None
    ordered = verify_stage_b_continuity(
        series=series, eligible_at_ms=eligible_at_ms, after=after, through=through, points=points,
    )
    if ordered is None:
        return None
    previous = None
    for point in ordered.points:
        if point.price == entry:
            return StageBEntryEvidence(point, entry, exact_touch=True)
        if order_kind == "BREAKOUT" and previous is not None and _strict_cross(previous.price, point.price, entry, side):
            return StageBEntryEvidence(point, entry, exact_touch=False)
        previous = point
    return None


@dataclass(frozen=True)
class _ProvenEventOrder:
    """Sequences from one generation with verified coverage and event order.

    Not constructed from a candle, a target observation or a bare later stop.
    The evidence adapter must establish the prefix, series and actual events;
    this type is not a substitute for proving those facts.
    """

    stop_sequence: int
    entry_sequence: int


def _native_pre_entry_stop_invalidates(*, new_policy: bool, order_kind: str, proof: Optional[_ProvenEventOrder]) -> bool:
    """A proven LIMIT invalidation is non-financial. No decision for the legacy path.

    False does not prove entry, cancel an existing action, or select a legacy rule.
    """
    return (new_policy is True and order_kind == "LIMIT" and proof is not None
            and type(proof.stop_sequence) is int and type(proof.entry_sequence) is int
            and 0 <= proof.stop_sequence < proof.entry_sequence)



def find_stage_b_pre_entry_stop(*, points: tuple[StageBPoint, ...], side: str,
                                  entry: StageBEntryEvidence, stop: Decimal) -> StageBPoint | None:
    """Choose the first proved stop strictly before LIMIT entry in a verified full prefix."""
    for point in points:
        if point.sequence >= entry.observation.sequence:
            break
        if _stop_reached(side, point.price, stop):
            return point
    return None


def _stop_reached(side: str, price: Decimal, stop: Decimal) -> bool:
    return (side == 'LONG' and price <= stop) or (side == 'SHORT' and price >= stop)


@dataclass(frozen=True)
class StageBExitEvidence:
    kind: str
    observation: StageBPoint
    written_price: Decimal
    target_index: int | None = None


def find_stage_b_exit_evidence(*, points: tuple[StageBPoint, ...], side: str, stop: Decimal,
                               pending_targets: tuple[tuple[int, Decimal], ...]) -> tuple[StageBExitEvidence, ...] | None:
    """Plan written-price milestones over a recovered suffix, with no DB side effects.

    The caller must verify the original cut, coverage and exact consumed predecessor.
    Conflicting levels have no safe ordering at one observation. A stop terminates
    the plan; the writer owns share accounting and may terminate it earlier.
    """
    if (side not in ('LONG', 'SHORT') or not isinstance(stop, Decimal) or not stop.is_finite() or stop <= 0
            or any(type(idx) is not int or idx < 1 or not isinstance(price, Decimal) or not price.is_finite()
                   or price <= 0 or _stop_reached(side, price, stop) for idx, price in pending_targets)
            or any(aidx >= bidx or (ap >= bp if side == 'LONG' else ap <= bp)
                   for (aidx, ap), (bidx, bp) in zip(pending_targets, pending_targets[1:]))):
        return None
    result = []
    next_target = 0
    for point in points:
        if _stop_reached(side, point.price, stop):
            result.append(StageBExitEvidence('STOP', point, stop))
            break
        while next_target < len(pending_targets):
            idx, price = pending_targets[next_target]
            if (side == 'LONG' and point.price < price) or (side == 'SHORT' and point.price > price):
                break
            result.append(StageBExitEvidence('TARGET', point, price, idx))
            next_target += 1
    return tuple(result)


@dataclass(frozen=True)
class EntryPlanAssessment:
    status: str
    effects: tuple = ()
    reason: str | None = None


def bind_plan_venue_candle(candle, *, series, last_ordered_point, interval_ms):
    """Qualify an already fetched Binance row against the sealed trade series.

    Never fetches, polls or substitutes a timestamp. A REST row can be the
    current unfinished bar; its own close timestamp is not a finality flag.
    """
    from capitalguard.domain.entry_plan import FinalCandle
    from capitalguard.infrastructure.market.binance_client import BinanceHistoricalCandle, FUTURES_KLINES, SPOT_KLINES

    approved = {'Futures': FUTURES_KLINES, 'Spot': SPOT_KLINES}
    if (not isinstance(candle, BinanceHistoricalCandle) or not isinstance(last_ordered_point, StageBPoint)
            or last_ordered_point.series != series or approved.get(series.market) != candle.provider_endpoint
            or candle.symbol != series.symbol or candle.market != series.market.upper()
            or type(candle.close_time_ms) is not int or type(interval_ms) is not int or interval_ms <= 0
            or candle.open_time.tzinfo is None):
        return None
    interval = candle.interval
    if (not isinstance(interval, str) or interval[-1:] not in ('m', 'h', 'd')
            or len(interval) > 4 or not interval[:-1].isascii() or not interval[:-1].isdecimal()):
        return None
    minutes = int(interval[:-1]) * {'m':1, 'h':60, 'd':1440}[interval[-1]]
    opening = int(candle.open_time.timestamp() * 1000)
    ending = candle.close_time_ms + 1
    if interval_ms != minutes * 60_000 or ending - opening != interval_ms or opening % interval_ms:
        return None
    if last_ordered_point.venue_ts_ms <= ending:
        return None
    return FinalCandle(candle.symbol, series.market, opening, ending, last_ordered_point.venue_ts_ms, True, candle.close)


def find_ordered_entry_plan_effects(*, plan, series, eligible_at_ms, after, through, points, stop, targets,
                                    side, prior=(), checkpoint=None, final_candle=None):
    """Use the existing ordered evidence boundary for structured recommendations.

    `after` is the acceptance cut, never a progress cursor. No caller may derive
    a venue point from a candle or a collapsed replay window. A price jump across
    an unfilled entry is not an execution. This function stages no effects.
    """
    from capitalguard.domain.entry_plan import EntryPlan, EntryPlanEffect, FinalCandle, close_is_proved, ordered_entry_plan

    series_markets = {'binance-spot-individual-trade': 'Spot', 'binance-spot-aggtrade': 'Spot',
                      'binance-um-futures-aggtrade': 'Futures'}
    hold = EntryPlanAssessment('ORDER_UNPROVED', reason='EFFECT_ORDER_UNPROVED')
    bad_candle = EntryPlanAssessment('ORDER_UNPROVED', reason='FINAL_CANDLE_PROOF_UNAVAILABLE')
    if (not isinstance(plan, EntryPlan) or side not in ('LONG', 'SHORT')
            or not isinstance(series, StageBSeries) or series.price_type != 'TRADE'
            or series_markets.get(series.source) != series.market):
        return hold
    coverage = verify_stage_b_continuity(series=series, eligible_at_ms=eligible_at_ms, after=after,
                                         through=through, points=points, checkpoint=checkpoint)
    if coverage is None:
        return EntryPlanAssessment('ORDER_UNPROVED', reason='MARKET_SEQUENCE_GAP')
    bound = dict(symbol=series.symbol, market=series.market, side=side, stop=stop, eligible_at_ms=eligible_at_ms)
    state = ordered_entry_plan(plan, prior, **bound)
    if state is None:
        return hold
    if state.closed_share == 100:
        return EntryPlanAssessment('NO_EFFECT')
    pending_targets = [(i, p, q) for i, p, q in targets if not any(ev.target == i for ev in prior)]
    out = []
    prev = coverage.predecessor
    # Check every venue interval before consuming anything after its boundary.
    # A later authenticated candle cannot stand in for a missing earlier one.
    candles = final_candle if isinstance(final_candle, tuple) else ((final_candle,) if final_candle is not None else ())
    due_stops = []
    all_points = ((prev,) if prev else ()) + coverage.points
    if plan.close_interval_ms is not None:
        if type(eligible_at_ms) is not int or not all_points:
            return bad_candle
        step = plan.close_interval_ms
        begin = max(eligible_at_ms, prev.venue_ts_ms if prev else eligible_at_ms)
        first_end = (begin // step + 1) * step
        last_end = all_points[-1].venue_ts_ms // step * step
        n_due = max(0, (last_end - first_end) // step + 1)
        if len(candles) != n_due:
            return bad_candle
        venue_times = {point.venue_ts_ms for point in all_points}
        bar_closes = {point.venue_ts_ms // step * step: point.price for point in all_points}
        for index, candle in enumerate(candles):
            if not isinstance(candle, FinalCandle):
                candle = bind_plan_venue_candle(candle, series=series, last_ordered_point=all_points[-1], interval_ms=step)
            # Require points on each side and a new enough qualified watermark
            # to place the official bar close between actual venue points.
            if (not isinstance(candle, FinalCandle) or not candle.matches(symbol=series.symbol, market=series.market,
                                   interval_ms=step, eligible_at_ms=eligible_at_ms)):
                return bad_candle
            if candle.end_ms != first_end + step * index or candle.end_ms in venue_times:
                return bad_candle
            if (bar_closes.get(candle.open_ms) != candle.close
                    or all_points[-1].venue_ts_ms < candle.sealed_market_through_ms):
                return bad_candle  # The final bar and the sealed trade series must describe the same final trade.
            if close_is_proved(plan=plan, candle=candle, **bound):
                due_stops.append(candle)
    elif candles:
        return bad_candle
    stop_candle_due = due_stops[0] if due_stops else None

    def append(effect):
        nonlocal state
        proposed = ordered_entry_plan(plan, (*prior, *out, effect), **bound)
        if proposed is None:
            return False
        out.append(effect)
        state = proposed
        return True

    for point in coverage.points:
        if stop_candle_due and point.venue_ts_ms > stop_candle_due.end_ms:
            if not state.fills or prev is None:
                return hold
            unfilled = tuple(i for i in range(len(plan.legs)) if i not in dict(state.fills) and i not in state.cancelled)
            effect = EntryPlanEffect(f'{series.source}:close:{stop_candle_due.end_ms}', prev.sequence * 2 + 1,
                                     'STOP', stop_candle_due.close, final_candle=stop_candle_due,
                                     unfilled_at_stop=unfilled, stop_exception='ORDERED_CANDLE_CLOSE' if unfilled else None)
            if not append(effect):
                return hold
            break
        pending = [i for i in range(len(plan.legs)) if i not in dict(state.fills) and i not in state.cancelled]
        stop_hit = plan.close_interval_ms is None and _stop_reached(side, point.price, stop)
        hits = [(i, p, q) for i, p, q in pending_targets if point.price >= p] if side == 'LONG' else [
            (i, p, q) for i, p, q in pending_targets if point.price <= p]
        fills = []
        for index in pending:
            leg = plan.legs[index]
            if leg.kind == 'CMP':
                if prev is not None or checkpoint is not None or len(prior) or point.sequence != after + 1:
                    return hold
                fills.append((index, point.price))
                continue
            edges = (leg.price,) if leg.price_to is None else (leg.price, leg.price_to)
            if point.price in edges:
                if (len(edges) == 2 and prev is not None and not (min(edges) <= prev.price <= max(edges))
                        and point.price != (max(edges) if prev.price > max(edges) else min(edges))):
                    return hold  # Opposite edge first observed after jumping over the nearer edge.
                fills.append((index, point.price))
            elif prev is not None and any(min(prev.price, point.price) < edge < max(prev.price, point.price) for edge in edges):
                return EntryPlanAssessment('ORDER_UNPROVED', reason='UNPROVED_GAP_ACROSS_ENTRY')
            elif prev is None and (point.price < min(edges) if side == 'LONG' else point.price > max(edges)):
                return hold  # The accepted horizon begins beyond a pending entry; no order to infer.
        if len(fills) > 1 or (fills and (stop_hit or (hits and state.fills))) or (state.fills and len(hits) > 1):
            return hold
        key = f'{series.source}:trade:{point.sequence}'
        if fills:
            index, price = fills[0]
            if not append(EntryPlanEffect(key, point.sequence * 2, 'FILL', price, leg=index)):
                return hold
        elif state.fills and stop_hit:
            if not append(EntryPlanEffect(key, point.sequence * 2, 'STOP', stop)):
                return hold
            break
        elif state.fills and hits:
            index, price, quantity = hits[0]
            if not append(EntryPlanEffect(key, point.sequence * 2, 'TARGET', price, target=index, close_share=quantity)):
                return hold
            pending_targets = [t for t in pending_targets if t[0] != index]
        elif stop_hit:
            return hold  # Pending-order invalidation has not been proved as an exit.
        if state.closed_share == 100:
            break
        prev = point
    return EntryPlanAssessment('PROVED' if out else 'NO_EFFECT', tuple(out))
