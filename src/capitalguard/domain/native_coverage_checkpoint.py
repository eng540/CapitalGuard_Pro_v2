"""Isolated checkpoint mechanics for a hypothetical verified point source.

Does not authenticate source events, define a Binance sequence contract, or
persist anything. A caller must lock the stored checkpoint and commit a
proposed advance with its evaluated effects in one transaction.
"""
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import Enum

from capitalguard.domain.native_result_intake import RecommendationIdentity


@dataclass(frozen=True)
class CoverageBasis:
    identity: RecommendationIdentity
    revision: str
    series: tuple[str, str, str, str, int]
    original_cut: int


@dataclass(frozen=True)
class VerifiedPoint:
    series: tuple[str, str, str, str, int]
    sequence: int
    price: Decimal


@dataclass(frozen=True)
class CoverageCheckpoint:
    basis: CoverageBasis
    last_point: VerifiedPoint | None = None


class Advance(str, Enum):
    NEXT = 'NEXT'
    DUPLICATE = 'DUPLICATE'
    GAP = 'GAP'
    CONFLICT = 'CONFLICT'
    MISSING_ORIGIN = 'MISSING_ORIGIN'
    UNVERIFIED_HISTORY = 'UNVERIFIED_HISTORY'


def propose(checkpoint, *, expected_basis, point):
    """Propose exactly one next point; an old unverifiable copy cannot advance."""
    if checkpoint is None:
        return Advance.MISSING_ORIGIN, None
    if (checkpoint.basis != expected_basis or type(expected_basis.original_cut) is not int
            or expected_basis.original_cut < 0 or not expected_basis.revision):
        return Advance.CONFLICT, checkpoint
    last = checkpoint.last_point
    for candidate in (point,) if last is None else (point, last):
        if (type(candidate) is not VerifiedPoint or candidate.series != expected_basis.series
                or type(candidate.sequence) is not int or candidate.sequence <= expected_basis.original_cut
                or type(candidate.price) is not Decimal or not candidate.price.is_finite() or candidate.price <= 0):
            return Advance.CONFLICT, checkpoint
    head = expected_basis.original_cut if last is None else last.sequence
    if point.sequence < head:
        return Advance.UNVERIFIED_HISTORY, checkpoint
    if point.sequence == head:
        return (Advance.DUPLICATE if point == last else Advance.CONFLICT), checkpoint
    if point.sequence != head + 1:
        return Advance.GAP, checkpoint
    return Advance.NEXT, replace(checkpoint, last_point=point)
