"""Durable, actor-scoped TradingView intake; no recommendation writer or publication."""
from __future__ import annotations

import hashlib
import json
import secrets

from sqlalchemy import func, select

from capitalguard.infrastructure.db.models import WebCommandAudit

COMMAND = 'TRADINGVIEW_RECOMMENDATION_DRAFT'


class TradingViewDraftError(ValueError):
    pass


def _lock(session, ref):
    if session.get_bind().dialect.name == 'postgresql':
        key = int.from_bytes(hashlib.sha256(ref.encode()).digest()[:8], 'big', signed=True)
        if not session.scalar(select(func.pg_try_advisory_xact_lock(key))):
            raise TradingViewDraftError('Draft operation in progress')


def _query(actor_id):
    return select(WebCommandAudit).where(WebCommandAudit.command_type == COMMAND,
                                         WebCommandAudit.actor_user_id == actor_id)


def stage_draft(session, actor_id, terms, *, event_id=None):
    """Retain immutable original terms. An optional source event ID identifies redelivery."""
    identity = secrets.token_hex(32) if event_id is None else hashlib.sha256(
        f'{actor_id}:{event_id}'.encode()).hexdigest()
    ref = 'tv-draft-' + identity
    request_hash = hashlib.sha256(json.dumps(terms, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    _lock(session, ref)
    prior = session.scalar(_query(actor_id).where(WebCommandAudit.idempotency_key == ref))
    if prior is not None:
        if prior.request_hash != request_hash:
            raise TradingViewDraftError('Draft event already recorded with different terms')
        if prior.status == 'DRAFT':
            return ref, 'PENDING_ANALYST_REVIEW'
        if prior.status == 'CONSUMED':
            return ref, 'CONSUMED'
        raise TradingViewDraftError('Draft event has no recognized state')
    session.add(WebCommandAudit(idempotency_key=ref, command_type=COMMAND, actor_user_id=actor_id,
                                target_type='TRADINGVIEW_INTAKE', target_id=0, request_hash=request_hash,
                                status='DRAFT', response_json={'terms': terms}))
    session.flush()
    return ref, 'PENDING_ANALYST_REVIEW'


def list_pending_drafts(session, actor_id):
    return list(session.scalars(_query(actor_id).where(WebCommandAudit.status == 'DRAFT')
                                .order_by(WebCommandAudit.id.desc()).limit(10)))


def get_pending_draft(session, actor_id, draft_id):
    return session.scalar(_query(actor_id).where(WebCommandAudit.status == 'DRAFT', WebCommandAudit.id == draft_id))


def claim_reviewed_draft(session, actor_id, ref):
    """A second preview of a consumed source draft cannot create another row."""
    _lock(session, ref)
    row = session.scalar(_query(actor_id).where(WebCommandAudit.idempotency_key == ref,
                                                WebCommandAudit.status == 'DRAFT'))
    if row is None:
        raise TradingViewDraftError('Source draft is no longer available for approval')
    return row



def mark_draft_consumed(row: WebCommandAudit, recommendation_id: int) -> None:
    """Mark the claimed intake in the same unit of work as the recommendation receipt."""
    if row.command_type != COMMAND or row.status != 'DRAFT':
        raise TradingViewDraftError('Source draft is not pending approval')
    row.status = 'CONSUMED'
    row.target_id = recommendation_id
