"""Shared typed Stage B test path. Fixtures supply attestations, never runtime inputs."""
from dataclasses import dataclass
from decimal import Decimal

from capitalguard.application.services.native_stage_b_recovery import (
    StageBPoint, StageBSeries, verify_stage_b_continuity,
)

Series = tuple[str, str, str, str, int]


@dataclass(frozen=True)
class EmptyInterval:
    series: Series
    original_cut: int
    covered_after: int
    covered_through: int
    verified: bool
    eligible_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class Point:
    series: Series
    sequence: int
    price: Decimal
    venue_ts_ms: int | None = None


@dataclass(frozen=True)
class Request:
    series: Series
    original: int
    original_proven: bool
    requested: int
    through: int
    points: tuple[Point, ...] = ()
    committed_cut: int | None = None
    certificate: EmptyInterval | None = None
    checkpoint: int | None = None
    eligible_at_ms: int | None = None


@dataclass(frozen=True)
class Verified:
    cut: int
    points: tuple[Point, ...]
    predecessor: Point | None = None


def verify(request: Request) -> Verified | None:
    r = request
    if (r.original_proven is not True
            or any(type(value) is not int for value in (r.original, r.requested, r.through))
            or not 0 <= r.original <= r.requested <= r.through
            or (r.committed_cut is not None and (type(r.committed_cut) is not int or r.requested != r.committed_cut))):
        return None
    if r.requested > r.original:
        c = r.certificate
        if (c is None or c.verified is not True or c.series != r.series
                or any(type(value) is not int for value in (c.original_cut, c.covered_after, c.covered_through))
                or c.original_cut != r.original or c.covered_after != r.original
                or c.covered_through != r.requested or c.eligible_ids):
            return None
    if r.checkpoint is not None and (type(r.checkpoint) is not int or not r.requested <= r.checkpoint <= r.through):
        return None
    if r.eligible_at_ms is not None:
        # Timed fixtures, including the PostgreSQL model, exercise the real
        # continuity primitive after checking synthetic attestations here.
        recovered = verify_stage_b_continuity(
            series=StageBSeries(*r.series), eligible_at_ms=r.eligible_at_ms,
            after=r.requested, through=r.through,
            points=tuple(StageBPoint(StageBSeries(*p.series), p.sequence, p.price, p.venue_ts_ms) for p in r.points),
        )
        if recovered is None:
            return None
        ordered = tuple(Point(r.series, p.sequence, p.price, p.venue_ts_ms) for p in recovered.points)
        if r.checkpoint is None or r.checkpoint == r.requested:
            return Verified(r.requested, ordered)
        count = r.checkpoint - r.requested
        return Verified(r.requested, ordered[count:], ordered[count - 1])
    # Earlier abstract fixtures intentionally have no source times and cannot
    # exercise the timed primitive or describe a usable live input.
    points: dict[int, Point] = {}
    for p in r.points:
        if (p.series != r.series or type(p.sequence) is not int or not r.requested < p.sequence <= r.through
                or not isinstance(p.price, Decimal) or not p.price.is_finite() or p.price <= 0
                or (p.sequence in points and points[p.sequence] != p)):
            return None
        points[p.sequence] = p
    ordered = tuple(points[k] for k in sorted(points))
    if len(ordered) != r.through - r.requested or any(
        p.sequence != r.requested + i for i, p in enumerate(ordered, 1)
    ):
        return None
    # Resume changes the output suffix only after original continuity was checked.
    predecessor = None
    if r.checkpoint is not None:
        predecessor = points.get(r.checkpoint) if r.checkpoint > r.requested else None
        ordered = tuple(p for p in ordered if p.sequence > r.checkpoint)
    return Verified(r.requested, ordered, predecessor)
