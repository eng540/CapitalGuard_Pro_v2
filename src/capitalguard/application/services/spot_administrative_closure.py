"""Owner-directed closure of explicitly reviewed, held scalar Spot records.

No historical source, price, market-result writer, follower write or direct Telegram call.
"""
import hashlib
import hmac
import json
import logging
from datetime import datetime, timezone

from capitalguard.domain.administrative_closure import EVENT, REASON
from capitalguard.domain.native_spot_paper import is_native_spot_paper_revision
from capitalguard.infrastructure.db.models import (
    PublicationDelivery, PublishedMessage, Recommendation,
    RecommendationStatusEnum as Status, UserTrade, UserTradeStatusEnum,
)
from capitalguard.infrastructure.db.uow import independent_read_session, independent_write_session
from capitalguard.infrastructure.market.market_venue import canonical_market, scalar_spot_cutover_utc, spot_feed_enabled

log = logging.getLogger(__name__)

NOTICE = ('إغلاق إداري بقرار المالك بعد إصلاح سبب انقطاع تغذية Spot السابقة. '
          'هذه ليست نتيجة سوق، ولا تسجّل سعر خروج أو عائداً للإغلاق.')


class Refused(Exception):
    pass


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value.utcoffset() is None else value.astimezone(timezone.utc)


def _destination_set(db, outbox, row_id, lock):
    # Bind the complete union of recorded original channels. A legacy mapping without a
    # unique confirmed CREATE, or a CREATE without a matching mapping, is a blocker.
    originals = db.query(PublishedMessage).filter_by(recommendation_id=row_id)
    creates = db.query(PublicationDelivery).filter_by(recommendation_id=row_id, operation='CREATE', status='SENT')
    if lock:
        originals, creates = originals.with_for_update(), creates.with_for_update()
    channels = {r.telegram_channel_id for r in originals} | {r.telegram_channel_id for r in creates}
    bindings = [(c, outbox._original_live_post(db, row_id, c)) for c in sorted(channels)]
    if not bindings or any(pin is None for _, pin in bindings):
        raise Refused(f'ORIGINAL_CHANNEL_POST_NOT_PROVEN:{row_id}')
    return bindings


def _read(db, lifecycle, ids, actor, apply_key, *, lock):
    outbox = lifecycle.outbox_service
    now = datetime.now(timezone.utc)
    queue = db.query(Recommendation).filter(Recommendation.id.in_(ids)).order_by(Recommendation.id)
    rows = (queue.with_for_update() if lock else queue).all()
    if [r.id for r in rows] != list(ids):
        raise Refused('EXACT_SCOPE_NOT_FOUND')
    existing = [[e for e in row.events if e.event_type == EVENT] for row in rows]
    if apply_key and all(row.status == Status.CLOSED and len(events) == 1
                         and events[0].event_data.get('scope_key') == apply_key
                         and events[0].event_data.get('owner_admin_id') == actor
                         and events[0].event_data.get('scope_ids') == list(ids)
                         for row, events in zip(rows, existing, strict=True)):
        return {'status': 'ALREADY_CLOSED', 'rows': [(r.id, _utc(r.closed_at).isoformat()) for r in rows]}
    cutoff = scalar_spot_cutover_utc()
    if not spot_feed_enabled() or cutoff is None or cutoff >= now:
        raise Refused('LIVE_SPOT_CUTOVER_NOT_ESTABLISHED')
    reviewed = []
    for row, events in zip(rows, existing, strict=True):
        if (events or row.status not in (Status.PENDING, Status.ACTIVE) or row.closed_at is not None
                or row.exit_price is not None or row.is_shadow or canonical_market(row.market) != 'Spot'
                or row.native_order_kind is not None or is_native_spot_paper_revision(row.native_acceptance_revision)
                or row.created_at is None or _utc(row.created_at) >= cutoff):
            raise Refused(f'NOT_OPEN_HELD_SCALAR_SPOT:{row.id}')
        for personal in (True, False):
            linked = db.query(UserTrade.id).filter(UserTrade.source_recommendation_id == row.id,
                UserTrade.is_personal.is_(personal),
                UserTrade.status.notin_((UserTradeStatusEnum.CLOSED, UserTradeStatusEnum.CANCELLED)))
            if (linked.with_for_update() if lock else linked).first() is not None:
                raise Refused(f'OPEN_FOLLOWER_OUTSIDE_SCOPE:{row.id}')
        bindings = _destination_set(db, outbox, row.id, lock)
        reviewed.append((row.id, row.public_ref, row.status.value, _utc(row.updated_at).isoformat(),
                         [e.id for e in row.events], bindings))
    key = hashlib.sha256(json.dumps([EVENT, REASON, NOTICE, actor, cutoff.isoformat(), reviewed],
                                   ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    if not lock:
        return {'status': 'REVIEW_REQUIRED', 'key': key, 'rows': reviewed}
    if apply_key != key:
        raise Refused('REVIEWED_SCOPE_CHANGED')
    for row, review in zip(rows, reviewed, strict=True):
        event_key = lifecycle._stage_administrative_recommendation_close(db, row, now, actor, key, ids)
        channels = [c for c, _ in review[-1]]
        from capitalguard.interfaces.formatting.channel_lifecycle import event_line
        notice_text = event_line('🗂️', row.asset, row.side,
                                 'أُغلقت إدارياً · لا نتيجة سوق مسجّلة')
        notices = outbox.enqueue_operation(db, row.id, channels, 'CLOSE', event_key,
                                          payload={'text': notice_text, 'administrative_scope_ids': list(ids)})
        pins = [(n.telegram_channel_id, (n.payload_json.get('lifecycle_reply_create_id'),
                                       n.payload_json.get('lifecycle_reply_to'))) for n in notices]
        if pins != review[-1]:
            raise Refused(f'CHANNEL_BINDING_CHANGED_UNDER_LOCK:{row.id}')
        outbox.enqueue_operation(db, row.id, channels, 'UPDATE', event_key)
    return {'status': 'CLOSED', 'key': key, 'rows': [(row.id, now.isoformat()) for row in rows]}


def administrative_spot(lifecycle, ids, *, actor, apply_key=None):
    if (type(actor) is not int or actor <= 0 or not 1 <= len(ids) <= 8
            or any(type(i) is not int or not 1 <= i <= 999999999 for i in ids)
            or len(set(ids)) != len(ids)):
        return {'status': 'REFUSED', 'reason': 'INVALID_EXACT_SCOPE'}
    if not lifecycle.outbox_service:
        return {'status': 'REFUSED', 'reason': 'DURABLE_CHANNEL_DELIVERY_UNAVAILABLE'}
    result = None
    try:
        with (independent_write_session() if apply_key else independent_read_session()) as db:
            result = _read(db, lifecycle, tuple(sorted(ids)), actor, apply_key, lock=bool(apply_key))
    except Refused as exc:
        return {'status': 'REFUSED', 'reason': str(exc)}
    except Exception as exc:
        log.warning('Spot administrative closure was interrupted: %s', type(exc).__name__)
        return {'status': 'COMMIT_UNCONFIRMED' if result and result['status'] == 'CLOSED' else 'FAILED'}
    return result


def pending_notice_ids(db):
    """Retain the entire batch's hold until every original-anchored notice is acknowledged."""
    scope = PublicationDelivery.payload_json['administrative_scope_ids']
    rows = db.query(PublicationDelivery.payload_json).filter(
        PublicationDelivery.operation == 'CLOSE', PublicationDelivery.status != 'SENT',
        scope.as_string().isnot(None),
    ).all()
    ids = set()
    for payload, in rows:
        batch = payload.get('administrative_scope_ids')
        if not isinstance(batch, list) or not 1 <= len(batch) <= 8 or any(type(i) is not int or i <= 0 for i in batch):
            raise ValueError('Invalid administrative notice scope')
        ids.update(batch)
    return frozenset(ids)


def administrative_receipts(ids, *, actor, key):
    """Private readback for an already committed exact batch. Never contact Telegram."""
    from capitalguard.infrastructure.db.models import RecommendationEvent

    ids = sorted(ids)
    if not 1 <= len(ids) <= 8 or len(ids) != len(set(ids)):
        return None
    with independent_read_session() as db:
        events = db.query(RecommendationEvent).filter(
            RecommendationEvent.recommendation_id.in_(ids), RecommendationEvent.event_type == EVENT,
        ).order_by(RecommendationEvent.recommendation_id).all()
        if [e.recommendation_id for e in events] != ids or any(
                (e.event_data or {}).get('owner_admin_id') != actor or e.event_data.get('scope_key') != key
                or e.event_data.get('scope_ids') != ids for e in events):
            return None
        pairs = []
        for event in events:
            matches = db.query(PublicationDelivery).filter(
                PublicationDelivery.recommendation_id == event.recommendation_id,
                PublicationDelivery.operation == 'CLOSE',
                PublicationDelivery.idempotency_key.endswith(f':event:event:{event.id}'),
            ).order_by(PublicationDelivery.telegram_channel_id).all()
            exact = [d for d in matches if (d.payload_json or {}).get('administrative_scope_ids') == ids]
            if not exact or len({d.telegram_channel_id for d in exact}) != len(exact):
                return None
            for d in exact:
                pairs.append(_receipt_row(event.recommendation_id, d))
        return pairs


def _receipt_row(rec_id, delivery):
    """Project the original and a proven ACK identity separately, for both private readers."""
    payload = delivery.payload_json
    anchor = payload.get('lifecycle_reply_to')
    reply = payload.get('telegram_reply_message_id')
    if delivery.status != 'SENT' or type(reply) is not int or reply <= 0 or reply == anchor:
        reply = None
    return {'rec_id': rec_id, 'channel_id': delivery.telegram_channel_id, 'original_post_id': anchor,
            'reply_message_id': reply, 'delivery_status': delivery.status, 'attempts': delivery.attempts,
            'sent_at': _utc(delivery.sent_at).isoformat() if delivery.sent_at is not None else None}


def _receipt_timing(delivery, persisted_event_time, proof):
    if not proof or persisted_event_time is None or delivery.sent_at is None:
        return None
    raw = (delivery.payload_json or {}).get('outbox_timing')
    if not isinstance(raw, dict):
        return None  # Existing deliveries predate this instrumentation.
    fields = ('enqueued_at', 'claimed_at', 'send_started_at', 'telegram_confirmed_at')
    try:
        staged, claimed, request, accepted = [datetime.fromisoformat(raw[k]) for k in fields]
        if any(stamp.utcoffset() is None for stamp in (staged, claimed, request, accepted)):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    persisted, ack = _utc(persisted_event_time), _utc(delivery.sent_at)
    if not staged <= claimed <= request <= accepted <= ack or persisted > ack:
        return None  # Never publish a duration from a backwards wall clock.
    def elapsed(more, less):
        return round((more - less).total_seconds() * 1000, 3)
    return {'event_to_ack_ms': elapsed(ack, persisted), 'outbox_row_to_claim_ms': elapsed(claimed, staged),
            'claim_to_request_ms': elapsed(request, claimed), 'telegram_call_ms': elapsed(accepted, request),
            'telegram_return_to_ack_ms': elapsed(ack, accepted)}


def exact_channel_receipt(rec_id, event_id, channel_id, anchor, *, actor, key=None):
    """Owner's already existing ordinary event, exact channel and confirmed original, read-only.

    Private admin identity is checked by the existing command; recommendation ownership
    is checked again here. The returned key confirms the exact immutable scope, not identity.
    """
    from capitalguard.application.services.publication_outbox_service import (
        _CHANNEL_NOTICE_OPERATIONS, _is_live_channel_notice, _LIVE_NOTICE_KEY, PublicationOutboxService,
    )
    from capitalguard.infrastructure.db.models import RecommendationEvent, User

    if (any(type(i) is not int or not 0 < i <= 2**31 - 1 for i in (rec_id, event_id, anchor))
            or type(actor) is not int or not 0 < actor < 2**63
            or type(channel_id) is not int or not (-2**63 <= channel_id < 0)
            or (key is not None and (not isinstance(key, str) or len(key) != 64 or not key.isascii()))):
        return None
    with independent_read_session() as db:
        owned_event = db.query(RecommendationEvent.event_type, RecommendationEvent.event_timestamp).select_from(RecommendationEvent).join(
            Recommendation, Recommendation.id == RecommendationEvent.recommendation_id,
        ).join(User, User.id == Recommendation.analyst_id).filter(
            RecommendationEvent.recommendation_id == rec_id, RecommendationEvent.id == event_id,
            User.telegram_user_id == actor, User.is_active.is_(True),
        ).one_or_none()
        if owned_event is None or owned_event[0] == EVENT:
            return None  # the eight remain under their existing exact-batch projection
        original = PublicationOutboxService._original_live_post(db, rec_id, channel_id)
        if original is None or original[1] != anchor:
            return None
        receipt_keys = [PublicationOutboxService._key(rec_id, channel_id, op, f'event:{event_id}')
                        for op in (_LIVE_NOTICE_KEY, *_CHANNEL_NOTICE_OPERATIONS)]
        candidates = db.query(PublicationDelivery).filter(
            PublicationDelivery.recommendation_id == rec_id, PublicationDelivery.telegram_channel_id == channel_id,
            PublicationDelivery.idempotency_key.in_(receipt_keys),
        ).limit(2).all()
        if len(candidates) != 1:
            return None
        delivery = candidates[0]
        payload = delivery.payload_json
        if (not isinstance(payload, dict) or not _is_live_channel_notice(delivery)
                or payload.get('administrative_scope_ids') is not None
                or type(payload.get('lifecycle_reply_create_id')) is not int
                or type(payload.get('lifecycle_reply_to')) is not int
                or (payload.get('lifecycle_reply_create_id'), payload.get('lifecycle_reply_to')) != original
                or (delivery.status == 'SENT' and delivery.telegram_message_id != anchor)):
            return None
        expected = hashlib.sha256(json.dumps(['exact-channel-receipt-v1', actor, rec_id, event_id,
            channel_id, original[0], anchor, delivery.id], separators=(',', ':')).encode()).hexdigest()
        if key is None:
            return {'key': expected}
        if not hmac.compare_digest(expected, key):
            return None
        result = {**_receipt_row(rec_id, delivery), 'event_id': event_id}
        timing = _receipt_timing(delivery, owned_event[1], result['reply_message_id'])
        if timing is not None:
            result['timing'] = timing
        return result
