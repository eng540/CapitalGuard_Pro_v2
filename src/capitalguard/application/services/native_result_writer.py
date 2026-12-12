"""Isolated candidate for native partial-result persistence; no runtime callers.

Only an independently validated new-policy contract may call this writer. The
caller owns commit, delivery and any publication authorization. No schema change.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from datetime import datetime, timezone
from enum import Enum
from hashlib import sha256
import json

from sqlalchemy import select

from capitalguard.application.services.lifecycle_service import LifecycleService

from capitalguard.domain.native_result_intake import (
    IntakeResult, ExitIntent, RecommendationIdentity, Status, decide,
)
from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent, RecommendationStatusEnum


_EVENT = 'NATIVE_RESULT_PARTIAL_V5C'
_FINAL = 'NATIVE_RESULT_FINAL_V5C'


@dataclass(frozen=True)
class AcceptedNativeContract:
    """Expected identity/basis from an already qualified native-policy reader."""
    identity: RecommendationIdentity
    entry: Decimal
    side: str


# Conservative snapshot of the fields affecting candidate evaluation. This is
# not a durable revision, provenance attestation or an acceptance operation.
_TERMS = ('asset', 'market', 'side', 'entry', 'order_type', 'stop_loss', 'targets', 'exit_strategy',
          'leverage_x', 'entry_activation_price', 'entry_activation_late', 'profit_stop_mode',
          'profit_stop_price', 'profit_stop_trailing_value', 'profit_stop_trailing_unit',
          'profit_stop_active', 'break_even_after_profit_pct', 'break_even_buffer')


def evaluation_terms_digest(row):
    def encode(value):
        if isinstance(value, Decimal) and value.is_finite():
            return {'decimal': str(value)}
        if isinstance(value, Enum):
            return {'enum': value.value}
        raise TypeError('unsupported evaluation value')

    values = {name: getattr(row, name) for name in _TERMS}
    canonical = json.dumps(values, default=encode, sort_keys=True, allow_nan=False, separators=(',', ':'))
    return sha256(('V5C_TERMS_1:' + canonical).encode('utf-8')).hexdigest()


def stage_partial(session, *, contract, intent, evidence, accepted_terms=None):
    """Under the canonical row lock, stage one partial effect without committing."""
    return _stage(session, contract=contract, intent=intent, evidence=evidence, accepted_terms=accepted_terms)


def stage_final(session, *, contract, intent, evidence, closed_at, record_notice_intent=False, accepted_terms=None):
    """Stage a terminal close of exactly the remaining original size."""
    if type(record_notice_intent) is not bool:
        return IntakeResult(Status.REJECTED, 'INVALID_NOTICE_POLICY')
    if not isinstance(closed_at, datetime) or closed_at.utcoffset() is None:
        return IntakeResult(Status.REJECTED, 'INVALID_CLOSE_TIME')
    return _stage(session, contract=contract, intent=intent, evidence=evidence,
                  closed_at=closed_at.astimezone(timezone.utc), record_notice_intent=record_notice_intent,
                  accepted_terms=accepted_terms)


def _stage(session, *, contract, intent, evidence, closed_at=None, record_notice_intent=False,
           accepted_terms=None):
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
    if accepted_terms is not None:
        try:
            current_terms = evaluation_terms_digest(row)
        except (ValueError, TypeError):
            return IntakeResult(Status.PENDING, 'CURRENT_EVALUATION_TERMS_UNAVAILABLE')
        if current_terms != accepted_terms:
            return IntakeResult(Status.PENDING, 'EVALUATION_TERMS_CHANGED')
    # Journal intent only: no destination, runnable outbox row, or remote delivery.
    notice = None
    if record_notice_intent:
        identity_data = json.dumps([contract.identity.reference, intent.key, 'V5C_RESULT_READY'], separators=(',', ':'))
        notice = {'key': sha256(identity_data.encode()).hexdigest(), 'state': 'AWAITING_ROUTING'}
    prior = []
    for event in row.events:
        data = event.event_data or {}
        if event.event_type in (_EVENT, _FINAL) and data.get('key') == intent.key:
            want = _FINAL if closed_at is not None else _EVENT
            if (event.event_type != want or data.get('notice_intent') != notice
                    or (closed_at is not None and data.get('closed_at') != closed_at.isoformat())):
                return IntakeResult(Status.REJECTED, 'CONFLICTING_EFFECT')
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
    if closed_at is not None and intent.original_share != row.open_size_percent:
        return IntakeResult(Status.REJECTED, 'NOT_REMAINING_SHARE')
    if closed_at is None and intent.original_share >= row.open_size_percent:
        return IntakeResult(Status.REJECTED, 'NOT_PARTIAL')
    if intent.original_share != intent.original_share.quantize(Decimal('.01')):
        return IntakeResult(Status.REJECTED, 'UNSUPPORTED_SHARE_PRECISION')
    # This policy cannot adopt a partially closed legacy row with no native trail.
    # Read committed contributions verbatim; never reconstruct them from edited terms.
    with localcontext() as ctx:
        ctx.prec = 48
        consumed, accumulated = Decimal(0), Decimal(0)
        keys = set()
        for event in row.events:
            if event.event_type == _FINAL:
                return IntakeResult(Status.REJECTED, 'INVALID_RETURN_HISTORY')
            if event.event_type != _EVENT:
                continue
            try:
                data = event.event_data
                key = data['key']
                part = Decimal(data['share'])
                contribution = Decimal(data['weighted_contribution_pct'])
                if (not isinstance(key, str) or not key or key in keys or not part.is_finite()
                        or not 0 < part < 100 or not contribution.is_finite()
                        or Decimal(data['entry_basis']) != contract.entry or data['side'] != contract.side):
                    raise ValueError
                keys.add(key)
                consumed += part
                accumulated += contribution
            except (InvalidOperation, KeyError, TypeError, ValueError):
                return IntakeResult(Status.REJECTED, 'INVALID_RETURN_HISTORY')
        if consumed + row.open_size_percent != 100:
            return IntakeResult(Status.REJECTED, 'INCOMPLETE_RETURN_HISTORY')
        sign = 1 if contract.side == 'LONG' else -1
        last = sign * (intent.price - contract.entry) / contract.entry * 100
        contribution = last * intent.original_share / 100
        cumulative = accumulated + contribution
    if closed_at is None:
        row.open_size_percent -= intent.original_share
    else:
        LifecycleService._apply_terminal_recommendation_fields(row, intent.price, closed_at=closed_at)
    session.add(RecommendationEvent(recommendation_id=row.id, event_type=_FINAL if closed_at is not None else _EVENT, event_data={
        'key': intent.key, 'price': str(intent.price), 'share': str(intent.original_share),
        'policy': 'V5C_CANDIDATE',
        'entry_basis': str(contract.entry), 'side': contract.side,
        'last_exit_price_return_pct': str(last),
        'weighted_contribution_pct': str(contribution),
        'weighted_closed_original_size_return_pct': str(cumulative),
        **({'closed_at': closed_at.isoformat()} if closed_at is not None else {}),
        **({'notice_intent': notice} if notice is not None else {}),
    }))
    return result
