"""Isolated candidate for native partial-result persistence; no runtime callers.

Only an independently validated new-policy contract may call this writer. The
caller owns commit, delivery and any publication authorization. No schema change.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from sqlalchemy import select

from capitalguard.domain.native_result_intake import (
    IntakeResult, ExitIntent, RecommendationIdentity, Status, decide,
)
from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent, RecommendationStatusEnum


_EVENT = 'NATIVE_RESULT_PARTIAL_V5C'


@dataclass(frozen=True)
class AcceptedNativeContract:
    """Expected identity/basis from an already qualified native-policy reader."""
    identity: RecommendationIdentity
    entry: Decimal
    side: str


def stage_partial(session, *, contract, intent, evidence):
    """Under the canonical row lock, stage one partial effect without committing.

    Terminal outcomes, live event handoff and delivery routing are out of scope.
    This function is not an attestation that a caller can qualify a real record.
    """
    if (type(contract) is not AcceptedNativeContract or type(contract.identity) is not RecommendationIdentity
            or not isinstance(contract.identity.reference, str) or not contract.identity.reference.strip()
            or not isinstance(contract.entry, Decimal) or not contract.entry.is_finite()
            or contract.entry <= 0 or contract.side not in ('LONG', 'SHORT')):
        return IntakeResult(Status.REJECTED, 'INVALID_CONTRACT')
    preflight = decide(identity=contract.identity, intent=intent, evidence=evidence)
    if preflight.status is Status.REJECTED:
        return preflight
    row = session.execute(select(Recommendation).where(
        Recommendation.public_ref == contract.identity.reference,
    ).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    if row is None or row.entry != contract.entry or row.side != contract.side:
        return IntakeResult(Status.REJECTED, 'IDENTITY_OR_BASIS_CHANGED')
    prior = []
    for event in row.events:
        data = event.event_data or {}
        if event.event_type == _EVENT and data.get('key') == intent.key:
            try:
                saved = ExitIntent(contract.identity, intent.key, Decimal(data['price']), Decimal(data['share']))
                if not saved.price.is_finite() or not saved.original_share.is_finite():
                    raise InvalidOperation
                prior.append(saved)
            except (InvalidOperation, KeyError, TypeError):
                return IntakeResult(Status.REJECTED, 'INVALID_COMMITTED_EFFECT')
    if len(prior) > 1:
        return IntakeResult(Status.REJECTED, 'AMBIGUOUS_COMMITTED_EFFECT')
    result = decide(identity=contract.identity, intent=intent, evidence=evidence, committed=prior[0] if prior else None)
    if result.status is not Status.READY:
        return result
    if row.is_shadow or row.status is not RecommendationStatusEnum.ACTIVE:
        return IntakeResult(Status.REJECTED, 'NOT_ACTIVE')
    if intent.original_share >= row.open_size_percent:
        return IntakeResult(Status.REJECTED, 'NOT_PARTIAL')
    if intent.original_share != intent.original_share.quantize(Decimal('.01')):
        return IntakeResult(Status.REJECTED, 'UNSUPPORTED_SHARE_PRECISION')
    row.open_size_percent -= intent.original_share
    session.add(RecommendationEvent(recommendation_id=row.id, event_type=_EVENT, event_data={
        'key': intent.key, 'price': str(intent.price), 'share': str(intent.original_share),
        'policy': 'V5C_CANDIDATE',
    }))
    return result
