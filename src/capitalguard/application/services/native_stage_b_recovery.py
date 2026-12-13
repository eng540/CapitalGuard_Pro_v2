"""Verify continuity of already-bound point observations, with no live caller.

Source approval, original eligibility, any attestation for an empty interval,
and the choice of aggregate versus individual evidence are external to this
module. A contiguous result alone does not authorize a lifecycle effect.
"""
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class StageBSeries:
    source: str
    market: str
    symbol: str
    price_type: str
    generation: int


@dataclass(frozen=True)
class StageBPoint:
    series: StageBSeries
    sequence: int
    price: Decimal
    venue_ts_ms: int


@dataclass(frozen=True)
class StageBContinuity:
    points: tuple[StageBPoint, ...]
    predecessor: StageBPoint | None = None


def verify_stage_b_continuity(
    *,
    series: StageBSeries,
    eligible_at_ms: int,
    after: int,
    through: int,
    points: tuple[StageBPoint, ...],
    checkpoint: StageBPoint | None = None,
) -> StageBContinuity | None:
    """Require every sequence in (after, through] from the bound series.

    The caller supplies the already-validated exclusive cut, time bound and,
    on resume, the durable predecessor. The requested interval still includes
    that predecessor and the whole prefix from the cut. On success return only
    the suffix after the checkpoint, plus its separately identified predecessor.
    An empty result is valid for an empty interval, not a missing interval.
    """
    if (not isinstance(series, StageBSeries)
            or any(not isinstance(label, str) or not label.strip()
                   for label in (series.source, series.market, series.symbol, series.price_type))
            or type(series.generation) is not int or series.generation < 0
            or any(type(value) is not int for value in (eligible_at_ms, after, through))
            or eligible_at_ms <= 0 or not 0 <= after <= through):
        return None

    def in_scope(point: StageBPoint) -> bool:
        return (isinstance(point, StageBPoint) and isinstance(point.series, StageBSeries)
                and type(point.series.generation) is int and point.series == series
                and type(point.sequence) is int and after < point.sequence <= through
                and type(point.venue_ts_ms) is int and point.venue_ts_ms >= eligible_at_ms
                and isinstance(point.price, Decimal) and point.price.is_finite() and point.price > 0)

    if checkpoint is not None and not in_scope(checkpoint):
        return None
    by_sequence: dict[int, StageBPoint] = {}
    for point in points:
        if not in_scope(point):
            return None
        previous = by_sequence.get(point.sequence)
        if previous is not None and previous != point:
            return None
        by_sequence[point.sequence] = point
    # The range checks and cardinality together prove sequence continuity; never
    # materialize a range proportional to the claimed span of an incomplete batch.
    if len(by_sequence) != through - after:
        return None
    ordered = tuple(by_sequence[key] for key in sorted(by_sequence))
    if any(left.venue_ts_ms > right.venue_ts_ms for left, right in zip(ordered, ordered[1:])):
        return None
    if checkpoint is None:
        return StageBContinuity(ordered)
    if by_sequence.get(checkpoint.sequence) != checkpoint:
        return None
    return StageBContinuity(ordered[checkpoint.sequence - after:], checkpoint)
