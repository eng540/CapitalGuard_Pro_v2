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
