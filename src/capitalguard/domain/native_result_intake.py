"""Pure decision boundary for a native recommendation result. Not wired to any writer."""
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum


class Status(Enum):
    READY = 'READY'
    PENDING = 'PENDING'
    DUPLICATE = 'DUPLICATE'
    REJECTED = 'REJECTED'


class Evidence(Enum):
    PROVEN = 'PROVEN'
    INSUFFICIENT = 'INSUFFICIENT'
    AMBIGUOUS = 'AMBIGUOUS'


@dataclass(frozen=True)
class RecommendationIdentity:
    reference: str


@dataclass(frozen=True)
class ExitIntent:
    recommendation: RecommendationIdentity
    key: str
    price: Decimal
    original_share: Decimal


@dataclass(frozen=True)
class IntakeResult:
    status: Status
    reason: str
    proposal: ExitIntent | None = None


def _valid_decimal(value):
    return isinstance(value, Decimal) and value.is_finite() and value > 0


def decide(*, identity, intent, evidence, committed=None):
    """Check one normalized effect; never synthesize identities, input evidence, or prices.

    ``committed`` is a caller-owned lookup scoped to the same recommendation and key.
    A future writer must do the lookup and commit atomically. The decision does no I/O.
    """
    if (type(identity) is not RecommendationIdentity or not isinstance(identity.reference, str)
            or not identity.reference.strip() or type(intent) is not ExitIntent
            or intent.recommendation != identity or not isinstance(intent.key, str) or not intent.key.strip()
            or not _valid_decimal(intent.price) or not _valid_decimal(intent.original_share)
            or intent.original_share > 100 or not isinstance(evidence, Evidence)):
        return IntakeResult(Status.REJECTED, 'INVALID_INPUT')
    if committed is not None:
        if committed == intent:
            return IntakeResult(Status.DUPLICATE, 'ALREADY_COMMITTED')
        return IntakeResult(Status.REJECTED, 'CONFLICTING_EFFECT')
    if evidence is not Evidence.PROVEN:
        return IntakeResult(Status.PENDING, 'EVIDENCE_NOT_PROVEN')
    return IntakeResult(Status.READY, 'PROVEN', intent)
