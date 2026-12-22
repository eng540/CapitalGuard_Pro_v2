"""User-confirmed G4 readings. Original Telegram data and the author's reading stay separate."""
from datetime import datetime, timezone
import re

from sqlalchemy import select

from capitalguard.infrastructure.db.models import (
    HistoricalCanonicalMessage, HistoricalForwardReceipt, HistoricalImportBatch,
    HistoricalMessageRevision, HistoricalRecommendationDraft,
)
from .historical_ai_routing_record import raw_text_sha256

CORRECTION_KIND = 'USER_CORRECTED_RECOMMENDATION'
USER_CONFIRMED = 'USER_CONFIRMED'


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def source_binding(receipt):
    """Server-side draft producer: bind exact text, not editable values or a reconstructed post."""
    rid = getattr(receipt, 'id', None)
    raw = getattr(receipt, 'raw_text', None)
    content_hash = getattr(receipt, 'content_hash', None)
    if type(rid) is not int or not raw or not content_hash:
        return None
    return {'receipt_id': rid, 'content_hash': content_hash, 'text_sha256': raw_text_sha256(raw)}


def bind_source(session, *, binding, owner_id, receiver_chat_id, source_chat_id, source_message_id, source_time, nowait=False):
    if not isinstance(binding, dict) or type(binding.get('receipt_id')) is not int:
        raise ValueError('Missing original receipt')
    receipt = session.scalar(select(HistoricalForwardReceipt).where(
        HistoricalForwardReceipt.id == binding['receipt_id']).with_for_update(nowait=nowait))
    if (receipt is None or receipt.forwarding_user_id != owner_id or receipt.receiver_chat_id != receiver_chat_id
            or receipt.validation_status not in {'STAGED', 'INGESTED'} or receipt.source_origin_type != 'CHANNEL'
            or not source_chat_id or not source_message_id or not source_time or not receipt.source_message_timestamp
            or receipt.source_chat_id != source_chat_id or receipt.source_message_id != source_message_id
            or _utc(receipt.source_message_timestamp) != _utc(source_time) or source_binding(receipt) != binding):
        raise ValueError('Original receipt does not match this confirmation')
    batch = session.get(HistoricalImportBatch, receipt.batch_id)
    if (batch is None or batch.requested_by_user_id != owner_id or batch.source_kind != 'TELEGRAM_FORWARD'
            or batch.status not in {'STAGING', 'DRY_RUN', 'EVIDENCE_INGESTED'}
            or (batch.metadata_json or {}).get('mode') != 'AUTO'):
        raise ValueError('Original batch is not eligible for confirmation')
    revision = session.scalar(select(HistoricalMessageRevision).join(HistoricalCanonicalMessage).where(
        HistoricalMessageRevision.receipt_id == receipt.id,
        HistoricalMessageRevision.content_hash == receipt.content_hash,
        HistoricalCanonicalMessage.source_kind == 'TELEGRAM',
        HistoricalCanonicalMessage.source_chat_id == source_chat_id,
        HistoricalCanonicalMessage.external_message_id == source_message_id))
    if (revision is None or revision.raw_text != receipt.raw_text or not revision.source_timestamp
            or _utc(revision.source_timestamp) != _utc(receipt.source_message_timestamp)):
        raise ValueError('Original revision does not match this confirmation')
    return batch, receipt, revision


def confirmed_record(values):
    # Stage 6: absent shares/weights stay null as corrected — never
    # completed to 100 here; zone edges and any number of entry levels
    # travel as written.
    def _opt(value):
        return None if value in (None, '') else str(value)
    targets = [{'price': str(t['price']),
                'pct': _opt(t.get('close_percent', t.get('percentage')))} for t in values['targets']]
    reading = {'asset': values['asset'], 'side': str(values['side']).upper(),
               'market': str(values['market']).strip().upper(), 'entry': str(values['entry']),
               'entry_high': _opt(values.get('entry_high')),
               'stop_loss': str(values['stop_loss']), 'targets': [t['price'] for t in targets],
               'target_levels': targets,
               'leverage': str(values['leverage']) if values.get('leverage') else None,
               'stop_close': str(values['stop_close']) if values.get('stop_close') else None}
    terms = values.get('entry_terms') or []
    if terms:
        reading['entry_levels'] = [
            {'price': str(t['price']), 'price_to': _opt(t.get('price_to')),
             'weight_pct': _opt(t.get('weight', t.get('weight_pct')))} for t in terms]
    return {'mode': 'CORRECTED_DRAFT', 'needs_review': False, 'reading': reading,
            'reading_source': 'user_corrected', 'market_source': USER_CONFIRMED}


def find_correction(session, *, revision_id, request_id, lock=False):
    if not isinstance(request_id, str) or not re.fullmatch(r'[0-9a-f]{32}', request_id):
        return None
    query = select(HistoricalRecommendationDraft).where(
        HistoricalRecommendationDraft.revision_id == revision_id,
        HistoricalRecommendationDraft.draft_kind == CORRECTION_KIND,
        HistoricalRecommendationDraft.correction_request_id == request_id)
    return session.scalar(query.with_for_update() if lock else query)


def store_confirmation(session, *, batch, receipt, revision, owner_id, request_id, record):
    from .historical_single_truth import projection_from_record

    if not isinstance(request_id, str) or not re.fullmatch(r'[0-9a-f]{32}', request_id):
        raise ValueError('Invalid correction request identity')
    projection = projection_from_record(record, {}, None)
    if projection['status'] != 'SUCCESS':
        raise ValueError('Incomplete approved reading')
    link = {**source_binding(receipt), 'revision_id': revision.id, 'batch_id': batch.id, 'user_id': owner_id}
    existing = find_correction(session, revision_id=revision.id, request_id=request_id)
    if existing is not None:
        stored = existing.evidence_chain_json or {}
        if stored.get('original_source') != link or stored.get('confirmed_reading') != record:
            raise ValueError('Conflicting confirmation for this request')
        return existing, False
    draft = HistoricalRecommendationDraft(
        revision_id=revision.id, draft_kind=CORRECTION_KIND, correction_request_id=request_id,
        confidence_score=0, status='ACCEPTED', reviewed_by_user_id=owner_id,
        reviewed_at=datetime.now(timezone.utc),
        adjudication_reason=USER_CONFIRMED,
        evidence_chain_json={'original_source': link, 'confirmed_reading': record,
                             'semantic_materialization': projection})
    session.add(draft)
    session.flush()
    return draft, True
