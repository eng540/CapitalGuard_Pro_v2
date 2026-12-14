"""Verify continuity of already-bound point observations, with no live caller.

Source approval, original eligibility, any attestation for an empty interval,
and the choice of aggregate versus individual evidence are external to this
module. A contiguous result alone does not authorize a lifecycle effect.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal


def stage_b_eligibility_limits(accepted_at: datetime) -> tuple[int, int] | None:
    """Bounds for floor-quantized venue milliseconds; no claim of clock/source authority.

    Points strictly below the earlier bound can be before acceptance; points
    at or above the later bound can be after it. A point in the intervening
    bucket cannot be ordered from these timestamps and is not a valid bracket.
    """
    if not isinstance(accepted_at, datetime) or accepted_at.utcoffset() is None:
        return None
    delta = accepted_at - datetime(1970, 1, 1, tzinfo=timezone.utc)
    micros = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    if micros < 1000:
        return None
    millis, rem = divmod(micros, 1000)
    return millis, millis + bool(rem)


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
    venue_ts_us: int | None = None


@dataclass(frozen=True)
class StageBContinuity:
    points: tuple[StageBPoint, ...]
    predecessor: StageBPoint | None = None


def _point_matches_series(point: StageBPoint, series: StageBSeries) -> bool:
    return (isinstance(point, StageBPoint) and isinstance(point.series, StageBSeries)
            and type(point.series.generation) is int and point.series == series
            and type(point.sequence) is int and point.sequence >= 0
            and type(point.venue_ts_ms) is int and point.venue_ts_ms > 0
            and (point.venue_ts_us is None or (type(point.venue_ts_us) is int
                 and point.venue_ts_us // 1000 == point.venue_ts_ms))
            and isinstance(point.price, Decimal) and point.price.is_finite() and point.price > 0)


def is_native_spot_sequence_fence(point, symbol) -> bool:
    if not isinstance(point, StageBPoint):
        return False
    series = StageBSeries('binance-spot-individual-trade', 'Spot', symbol, 'TRADE', 0)
    return _point_matches_series(point, series) and point.venue_ts_us is not None


def verify_stage_b_continuity(
    *,
    series: StageBSeries,
    eligible_at_ms: int | None,
    after: int,
    through: int,
    points: tuple[StageBPoint, ...],
    checkpoint: StageBPoint | None = None,
) -> StageBContinuity | None:
    """Require every sequence in (after, through] from the bound series.

    The caller supplies the already-validated exclusive cut, time bound (or
    None for the explicit native Spot sequence policy) and,
    on resume, the durable predecessor. The requested interval still includes
    that predecessor and the whole prefix from the cut. On success return only
    the suffix after the checkpoint, plus its separately identified predecessor.
    An empty result is valid for an empty interval, not a missing interval.
    """
    if (not isinstance(series, StageBSeries)
            or any(not isinstance(label, str) or not label.strip()
                   for label in (series.source, series.market, series.symbol, series.price_type))
            or type(series.generation) is not int or series.generation < 0
            or any(type(value) is not int for value in (after, through))
            or (eligible_at_ms is not None and (type(eligible_at_ms) is not int or eligible_at_ms <= 0))
            or (eligible_at_ms is None and (series.source, series.market, series.price_type, series.generation)
                != ('binance-spot-individual-trade', 'Spot', 'TRADE', 0))
            or not 0 <= after <= through):
        return None

    def in_scope(point: StageBPoint) -> bool:
        return (_point_matches_series(point, series) and after < point.sequence <= through
                and (point.venue_ts_us is not None if eligible_at_ms is None else point.venue_ts_ms >= eligible_at_ms))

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
    if any((left.venue_ts_ms, left.venue_ts_us or 0) > (right.venue_ts_ms, right.venue_ts_us or 0)
           or (left.venue_ts_us is None) != (right.venue_ts_us is None)
           for left, right in zip(ordered, ordered[1:])):
        return None
    if checkpoint is None:
        return StageBContinuity(ordered)
    if by_sequence.get(checkpoint.sequence) != checkpoint:
        return None
    return StageBContinuity(ordered[checkpoint.sequence - after:], checkpoint)


@dataclass(frozen=True)
class StageBEligibilityBoundary:
    """A structurally verified cut, not proof that the series is authoritative."""

    prior: StageBPoint
    first_eligible: StageBPoint

    @property
    def exclusive_cut(self) -> int:
        return self.prior.sequence


def verify_stage_b_eligibility_boundary(
    *,
    series: StageBSeries,
    eligible_at_ms: int | None,
    prior: StageBPoint,
    first_eligible: StageBPoint,
) -> StageBEligibilityBoundary | None:
    """Bracket the original time bound with adjacent points of one bound series.

    Caller must provide the original durable time and an authoritative series
    whose timestamps and sequence semantics support this check. A missing prior
    point, time tie at the boundary, or skipped point proves no cut. This never
    substitutes a restart checkpoint for the original eligibility evidence.
    """
    if ((eligible_at_ms is not None and (type(eligible_at_ms) is not int or eligible_at_ms <= 0))
            or not isinstance(prior, StageBPoint) or not isinstance(first_eligible, StageBPoint)
            or type(prior.sequence) is not int or type(first_eligible.sequence) is not int
            or type(prior.venue_ts_ms) is not int or type(first_eligible.venue_ts_ms) is not int
            or (eligible_at_ms is not None and not 0 < prior.venue_ts_ms < eligible_at_ms <= first_eligible.venue_ts_ms)
            or (eligible_at_ms is None and not (
                _point_matches_series(prior, series) and _point_matches_series(first_eligible, series)
                and prior.venue_ts_us is not None and first_eligible.venue_ts_us is not None
                and prior.venue_ts_us <= first_eligible.venue_ts_us))
            or (prior.venue_ts_us is None) != (first_eligible.venue_ts_us is None)
            or first_eligible.sequence != prior.sequence + 1):
        return None
    if (not _point_matches_series(prior, series)
            or verify_stage_b_continuity(series=series, eligible_at_ms=eligible_at_ms,
                                         after=prior.sequence, through=first_eligible.sequence,
                                         points=(first_eligible,)) is None):
        return None
    return StageBEligibilityBoundary(prior, first_eligible)


@dataclass(frozen=True)
class StageBStoredAcceptance:
    """Snapshot the caller reads from durable acceptance, not from a retry request."""

    revision: str
    eligible_at_ms: int | None
    series: StageBSeries
    original: StageBEligibilityBoundary


@dataclass(frozen=True)
class StageBRecoveryWindow:
    """Series horizon supplied by the designated evidence owner, not by the batch."""

    revision: str
    eligible_at_ms: int | None
    series: StageBSeries
    through: int


def recover_stage_b_acceptance(
    *,
    stored: StageBStoredAcceptance,
    window: StageBRecoveryWindow,
    points: tuple[StageBPoint, ...],
    checkpoint: StageBPoint | None = None,
) -> StageBContinuity | None:
    """Check the entire original window before emitting a resumed suffix.

    The caller still owns fetching the persisted acceptance under its write
    invariant, authenticating the series/horizon, and choosing its granularity.
    These input dataclasses grant no authority and do not stage any effect.
    """
    if (not isinstance(stored, StageBStoredAcceptance)
            or not isinstance(window, StageBRecoveryWindow)
            or not isinstance(stored.original, StageBEligibilityBoundary)
            or type(stored.revision) is not str or not stored.revision.strip()
            or type(window.revision) is not str or window.revision != stored.revision
            or (window.eligible_at_ms is not None and type(window.eligible_at_ms) is not int)
            or window.eligible_at_ms != stored.eligible_at_ms
            or not isinstance(window.series, StageBSeries) or type(window.series.generation) is not int
            or window.series != stored.series or type(window.through) is not int):
        return None
    bound = verify_stage_b_eligibility_boundary(
        series=stored.series, eligible_at_ms=stored.eligible_at_ms,
        prior=stored.original.prior, first_eligible=stored.original.first_eligible,
    )
    if bound is None or window.through < bound.first_eligible.sequence:
        return None
    ordered = verify_stage_b_continuity(
        series=stored.series, eligible_at_ms=stored.eligible_at_ms, after=bound.exclusive_cut,
        through=window.through, points=points,
    )
    if ordered is None or not ordered.points or ordered.points[0] != bound.first_eligible:
        return None
    if checkpoint is None:
        return ordered
    # Do not let an in-range checkpoint stand in for the first verified point.
    # Full continuity and the exact first point were established above.
    if not _point_matches_series(checkpoint, stored.series):
        return None
    offset = checkpoint.sequence - bound.first_eligible.sequence
    if not 0 <= offset < len(ordered.points) or checkpoint != ordered.points[offset]:
        return None
    return StageBContinuity(ordered.points[offset + 1:], checkpoint)
