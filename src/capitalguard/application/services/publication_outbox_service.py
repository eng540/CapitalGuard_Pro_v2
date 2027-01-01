import asyncio
import html
import json
import inspect
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import String, cast, event, func, or_
from sqlalchemy.orm import Session

from capitalguard.infrastructure.db.models import (
    PublicationDelivery,
    PublicationDeliveryOperation,
    PublicationDeliveryStatus,
    PublishedMessage,
    Recommendation,
    RecommendationChannelRef,
    RecommendationEvent,
    User,
    UserTrade,
    UserTradeEvent,
)
from capitalguard.application.display_presentation import display_ref_or_unavailable, scoped_display_ref
from capitalguard.application.services.identity_service import IdentityService
from capitalguard.domain.entry_plan import reviewed_plan_terms
from capitalguard.domain.native_spot_paper import is_native_spot_paper_revision
from capitalguard.application.services.publication_pickup_trace import PickupScan, PickupTrace, Stamp, pickup_stamp
from capitalguard.config import settings
from capitalguard.domain.ports import (
    NotificationReplyAnchorUnavailable, TelegramReplyOriginalNotFound,
    TelegramRetryAfter, TelegramSendRejected, TelegramSendUnconfirmed)
from capitalguard.infrastructure.db.uow import session_scope
from capitalguard.interfaces.formatting.channel_lifecycle import (
    append_display_number, event_line, face_percent, face_price, face_share)
from capitalguard.infrastructure.observability.metrics import (
    OUTBOX_ATTEMPTS_TOTAL,
    OUTBOX_DELIVERIES_TOTAL,
    OUTBOX_QUEUE_SIZE,
)
from capitalguard.application.services.channel_post_edit_audit import (
    ABSENCE_ALERT, ALERT as CHANNEL_EDIT_ALERT, record_unavailable_reply_anchor, settle_system_post, telegram_ack,
)
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

logger = logging.getLogger(__name__)

_DUE_BATCH_LIMIT = 25
_COMMIT_WAKES = 'publication_due_worker_wakes_v1'
_COMMIT_PICKUP = 'publication_pickup_samples_v1'


def _wake_on_outer_commit(session: Session, service, pickup: tuple[int, Stamp] | None = None) -> None:
    if not isinstance(session, Session):
        return
    transaction = session.get_nested_transaction() or session.get_transaction()
    if transaction is not None:
        session.info.setdefault(_COMMIT_WAKES, {}).setdefault(transaction, set()).add(service)
        if pickup is not None:
            session.info.setdefault(_COMMIT_PICKUP, {}).setdefault(transaction, {}).setdefault(service, pickup)


@event.listens_for(Session, 'after_commit')
def _committed_wake(session: Session) -> None:
    pending = session.info.get(_COMMIT_WAKES)
    if not pending:
        return
    nested = session.get_nested_transaction()
    transaction = nested or session.get_transaction()
    workers = pending.pop(transaction, ())
    pickup = session.info.get(_COMMIT_PICKUP)
    staged = pickup.pop(transaction, {}) if pickup is not None else {}
    if nested is not None:
        if workers:
            pending.setdefault(nested.parent, set()).update(workers)
        if staged:
            parent = pickup.setdefault(nested.parent, {})
            for worker, stamp in staged.items():
                parent.setdefault(worker, stamp)
        return
    for worker in workers:
        if worker in staged:
            worker._pickup_trace.producer_committed(*staged[worker])
        worker._notify_committed_insert()


@event.listens_for(Session, 'after_transaction_end')
def _drop_uncommitted_wake(session: Session, transaction) -> None:
    for key in (_COMMIT_WAKES, _COMMIT_PICKUP):
        pending = session.info.get(key)
        if pending is not None:
            pending.pop(transaction, None)
            if not pending:
                session.info.pop(key, None)


def _safe_error_code(exc: BaseException) -> str:
    """Operator-diagnosable, secret-free failure code: exception type plus an
    integer HTTP status when the exception carries one. Never the message,
    URL or exception chain (network errors can embed bot-token URLs)."""
    code = type(exc).__name__
    for attr in ("status_code", "status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
            return f"{code}:{attr}={value}"
    return code


class TelegramNotConfirmed(RuntimeError):
    """Telegram did not confirm an edit or reply. Raised so the row retries instead of being marked SENT."""


class OrderedSpotDestinationChanged(RuntimeError):
    """A reviewed channel/post binding no longer matches; do not send or edit."""


class PlanCardBindingUnresolved(RuntimeError):
    """No standing sent plan card can be proven for this channel, so
    the card UPDATE must not edit a guessed message."""


def _utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _is_ops_drill_payload(payload) -> bool:
    """Owner acceptance-drill row (ops_drill): a designed bound-crossing
    failure for the ops sweep only. It is never due, never sent, never
    replaced and never alarmed about by the delivery path — live
    2026-12-26 the maintenance edit-bound scan turned the accumulated
    drill row into a real REPLACE delivery to the synthetic drill
    destination, which exhausted its attempts and raised an unlabelled
    exhaustion alarm indistinguishable from a real failure."""
    return bool(isinstance(payload, dict) and payload.get('ops_drill_row'))


def _payload_key(key):
    """One payload key as a light SQL extract (never the whole payload).

    The 15-second maintenance sweep used to fetch full ORM rows —
    payload_json carries the Arabic card text — for up to 250 rows a
    cycle, which on a remote metered database (Neon) burned ~1.45GB
    of network transfer a day. Extracting only the judged keys keeps
    the same decisions at a few dozen bytes a row."""
    return PublicationDelivery.payload_json[key]


def _payload_key_text(key):
    # cast: SQLite JSON_EXTRACT returns JSON true as integer 1 while
    # PostgreSQL ->> returns 'true'; as text both compare the same.
    return cast(PublicationDelivery.payload_json[key].as_string(), String)


def _payload_flag_not_set(key):
    """SQL prefilter: key absent or definitely not JSON true.

    PostgreSQL renders JSON true as 'true', SQLite as 1; any other
    truthy value still reaches the Python check on the extracted
    key, so semantics stay exactly the payload.get() ones."""
    text = _payload_key_text(key)
    return or_(text.is_(None), text.notin_(('true', '1')))


def _payload_key_missing(key):
    """SQL prefilter: key absent, JSON null, or empty string."""
    text = _payload_key_text(key)
    return or_(text.is_(None), text == '')


_CHANNEL_NOTICE_OPERATIONS = (PublicationDeliveryOperation.REPLY.value, PublicationDeliveryOperation.CLOSE.value)
_LIVE_NOTICE_KEY = 'LIFECYCLE_NOTICE'
LIVE_ANCHOR_BLOCKED = 'LIVE_LIFECYCLE_REPLY_ANCHOR_BLOCKED'
LIVE_SEND_UNCONFIRMED = 'LIVE_LIFECYCLE_REPLY_UNCONFIRMED'
EDIT_SEND_UNCONFIRMED = 'POST_EDIT_ALERT_UNCONFIRMED'
ABSENCE_SEND_UNCONFIRMED = 'POST_ABSENCE_ALERT_UNCONFIRMED'
CREATE_SEND_UNCONFIRMED = 'CREATE_SEND_UNCONFIRMED'
REPLACE_SEND_UNCONFIRMED = 'REPLACE_SEND_UNCONFIRMED'
PRIVATE_SEND_UNCONFIRMED = 'PRIVATE_SEND_UNCONFIRMED'
# Terminal codes meaning Telegram may already hold the message: no path
# (scanner, direct publish, recovery) may ever re-send such a row.
UNCONFIRMED_CODES = frozenset({
    LIVE_SEND_UNCONFIRMED, EDIT_SEND_UNCONFIRMED, ABSENCE_SEND_UNCONFIRMED,
    CREATE_SEND_UNCONFIRMED, REPLACE_SEND_UNCONFIRMED, PRIVATE_SEND_UNCONFIRMED,
    'TELEGRAM_SEND_UNCONFIRMED', 'ORDERED_SPOT_SEND_UNCONFIRMED'})


def _unconfirmed_code(row):
    if _is_ordered_spot_notice(row):
        return 'ORDERED_SPOT_SEND_UNCONFIRMED'
    if _is_live_channel_notice(row) or _is_plan_channel_notice(row):
        return LIVE_SEND_UNCONFIRMED
    if row.operation in _PRIVATE_POST_ALERTS:
        return _PRIVATE_POST_ALERTS[row.operation]
    return {'CREATE': CREATE_SEND_UNCONFIRMED, REPLACE: REPLACE_SEND_UNCONFIRMED}.get(
        row.operation, PRIVATE_SEND_UNCONFIRMED)
_PRIVATE_POST_ALERTS = {CHANNEL_EDIT_ALERT: EDIT_SEND_UNCONFIRMED, ABSENCE_ALERT: ABSENCE_SEND_UNCONFIRMED}
DELIVERY_ALERT = PublicationDeliveryOperation.DELIVERY_ALERT.value
REPLACE = PublicationDeliveryOperation.REPLACE.value


def face_identity_message_id(operation, target_message_id):
    """Message id the channel face may link to for this delivery.

    CREATE/REPLACE post a new card whose own id is unknown before sending;
    linking the standing card would point at the message REPLACE deletes
    right after landing (item 27 repeat), so they link the channel only.
    UPDATE/REPLY/CLOSE act on the standing card itself and keep its id.
    """
    if operation in (PublicationDeliveryOperation.CREATE.value, REPLACE):
        return None
    return target_message_id
# Named attempt limits (outputs-C §7/§9): confirmed-not-sent failures retry
# with spacing up to the operation's limit, then exhaustion alarms the
# analyst/recipient and the owner. Retry-After waits never consume the
# limit; an unconfirmed send is never blindly re-sent at any count.
ATTEMPT_LIMITS = {'CREATE': 5, 'UPDATE': 8, 'REPLY': 5, 'CLOSE': 5,
                  'FOLLOWER_NOTICE': 5, 'REPLACE': 5, DELIVERY_ALERT: 5,
                  CHANNEL_EDIT_ALERT: 5, ABSENCE_ALERT: 5}
EDIT_COMPLETION_BOUND_SECONDS = 600.0   # card edit: done or replaced by then
PUBLISH_STUCK_DELETE_SECONDS = 120.0    # stuck publish: try deleting previous
PREVIOUS_DELETE_WINDOW_SECONDS = 48 * 3600.0
ANALYST_EDIT_GROUP_SECONDS = 60.0
SUPERSEDED = 'SUPERSEDED_BY_NEWER_EVENT'

# Arabic face of the delivery row's own last_error codes. The exhaustion
# alarm derives its reason from the outbox row itself (the natural path
# sets last_error before alarming); a code with no entry here renders an
# explicitly declared general reason, never an invented detail and never
# the raw internal code.
_ALARM_REASON_AR = {
    'STALE_PROCESSING': 'توقفت معالجة التسليم قبل اكتمالها حتى حد المحاولات المسمى',
    'TELEGRAM_FORBIDDEN': 'رفض تيليغرام التسليم إلى الوجهة',
    'TELEGRAM_SEND_REJECTED': 'رفض تيليغرام إرسال الرسالة إلى الوجهة',
    'EDIT_BOUND_REPLACED': 'تجاوز تحديث البطاقة حد المحاولات فاستُبدلت',
    'PLAN_CARD_BINDING_UNRESOLVED': 'تعذّر تثبيت بطاقة خطة الدخول المنشورة فلم يُحرَّر تحديثها',
    'CARD_BUILD_FAILED': 'تعذّر بناء بطاقة التوصية فلم يكتمل التسليم',
    'ORDERED_SPOT_DESTINATION_CHANGED': 'تغيّرت وجهة التسليم قبل الإرسال فلم يُرسل',
    'LIVE_LIFECYCLE_REPLY_ANCHOR_BLOCKED': 'تعذّر تثبيت مرساة رد إشعار الحدث فلم يُرسل',
    'SHADOW_NOT_ACTIVATED': 'لم يكتمل تفعيل التوصية فلم تُنشر',
    'TELEGRAM_RETRY_AFTER': 'طلب تيليغرام تأجيل الإرسال (حد المعدل)',
    'CREATE_SEND_UNCONFIRMED': 'انقطع تأكيد إرسال البطاقة قبل تثبيت النتيجة',
    'REPLACE_SEND_UNCONFIRMED': 'انقطع تأكيد إرسال البطاقة البديلة قبل تثبيت النتيجة',
    'PRIVATE_SEND_UNCONFIRMED': 'انقطع تأكيد إرسال الإشعار الخاص قبل تثبيت النتيجة',
    'LIVE_LIFECYCLE_REPLY_UNCONFIRMED': 'انقطع تأكيد إرسال إشعار الحدث قبل تثبيت النتيجة',
    'POST_EDIT_ALERT_UNCONFIRMED': 'انقطع تأكيد إرسال تنبيه تعديل المنشور قبل تثبيت النتيجة',
    'POST_ABSENCE_ALERT_UNCONFIRMED': 'انقطع تأكيد إرسال تنبيه غياب المنشور قبل تثبيت النتيجة',
    'TELEGRAM_SEND_UNCONFIRMED': 'انقطع تأكيد إرسال تيليغرام قبل تثبيت النتيجة',
    'ORDERED_SPOT_SEND_UNCONFIRMED': 'انقطع تأكيد إرسال الإشعار قبل تثبيت النتيجة',
}
_ALARM_REASON_UNKNOWN_AR = (
    'سبب عام معلن: تعذّر التسليم، والسبب التفصيلي غير معروف من سجل التسليم')
_ALARM_REASON_UNRECORDED_AR = 'السبب التفصيلي غير مسجل في سجل التسليم'


def _alarm_reason_ar(delivery, kind, reason_ar) -> str:
    """Reason from the outbox row's last_error, not the caller's generic.

    A known row code wins over any caller text; an unknown row code is a
    declared general reason; the caller text is used only where the row
    carries no code (or for containment, whose reason is the failed
    delete of the original card, not this row's delivery error).
    """
    caller = str(reason_ar or '').strip()
    if kind == 'containment' and caller:
        return caller
    code = str(getattr(delivery, 'last_error', None) or '').strip()
    if code in _ALARM_REASON_AR:
        return _ALARM_REASON_AR[code]
    if code:
        return _ALARM_REASON_UNKNOWN_AR
    return caller or _ALARM_REASON_UNRECORDED_AR


def _retry_after_seconds(exc):
    for value in (getattr(exc, 'retry_after', None),
                  getattr(getattr(exc, 'parameters', None), 'retry_after', None)):
        try:
            seconds = float(value)
        except (TypeError, ValueError) as exc:
            _log_swallowed(logger, 'publication_outbox:retry_after_parse', exc,
                           level=logging.DEBUG)
            continue
        if seconds >= 0:
            return seconds
    return None


def _notice_priority(operation, payload):
    """Close/stop before target/activation before edits (outputs-C §7);
    a card edit precedes its own event reply; private financial notices
    ride with their event class. Explicit payload priority wins."""
    explicit = (payload or {}).get('priority')
    if type(explicit) is int:
        return explicit
    text = str((payload or {}).get('text') or '')
    if operation == 'CLOSE' or text.startswith(('🛑', '🏆', '🔐')) and 'أُغلق' in text:
        return 0
    if operation in ('CREATE', REPLACE):
        return 1
    if operation == 'UPDATE':
        return 2
    if operation in ('REPLY', 'FOLLOWER_NOTICE'):
        if text.startswith(('✏️', '🔒')) or (payload or {}).get('notice_kind') == 'analyst_edit':
            return 4
        return 3
    return 3


def _is_edit_notice(payload):
    return isinstance(payload, dict) and payload.get('notice_kind') == 'analyst_edit'


def _notice_event_time(payload, row=None):
    """When the notice's financial event occurred, never when its
    delivery row happened to be (re-)enqueued: the stamped
    ``notice_event_at`` first, then the saved row's creation time for
    rows saved before the stamp existed."""
    value = payload.get('notice_event_at') if isinstance(payload, dict) else None
    if isinstance(value, datetime):
        return _utc(value)
    if isinstance(value, str) and value:
        try:
            return _utc(datetime.fromisoformat(value.replace('Z', '+00:00')))
        except ValueError as exc:
            _log_swallowed(logger, 'publication_outbox:notice_event_time_parse',
                           exc, level=logging.DEBUG)
    return _utc(getattr(row, 'created_at', None))


def _payload_time(payload, key):
    """One stamped time from a payload, or None when absent/unreadable."""
    value = payload.get(key) if isinstance(payload, dict) else None
    if isinstance(value, datetime):
        return _utc(value)
    if isinstance(value, str) and value:
        try:
            return _utc(datetime.fromisoformat(value.replace('Z', '+00:00')))
        except ValueError as exc:
            _log_swallowed(logger, 'publication_outbox:edit_group_time_parse',
                           exc, level=logging.DEBUG)
    return None


def _edit_group_span(payload, row=None):
    """(earliest, latest) edit occurrence inside one grouped notice.

    The earliest is the group's single window anchor: it is stamped
    when edits merge (``edit_group_first_at``) and never slides to
    the latest edit, so a chain of edits 40 seconds apart cannot
    stretch one notice past the 60-second window. A notice saved
    before the stamp existed spans only its own occurrence."""
    first = _payload_time(payload, 'edit_group_first_at')
    last = _payload_time(payload, 'edit_group_last_at')
    own = _notice_event_time(payload, row)
    first = first if first is not None else own
    last = last if last is not None else own
    if first is None or last is None:
        known = first if first is not None else last
        return known, known
    return min(first, last), max(first, last)


def _edit_group_members(payload, row=None):
    """The individual edits inside one grouped notice, oldest first,
    each with its own occurrence/order stamps. A notice saved before
    members were recorded is its own single member. Members let a
    later-arriving older edit regroup pending notices onto the same
    anchored partition the successful-deposit path would have made,
    instead of the partition depending on arrival order."""
    members = payload.get('edit_group_members') if isinstance(payload, dict) else None
    if isinstance(members, list) and members:
        normalized = []
        for member in members:
            if not isinstance(member, dict):
                continue
            normalized.append({
                'at': member.get('at'),
                'seq': member.get('seq') if type(member.get('seq')) is int else None,
                'intent_id': (member.get('intent_id')
                              if type(member.get('intent_id')) is int else None),
                'watermark': (member.get('watermark')
                              if type(member.get('watermark')) is int else None),
                'recovered': bool(member.get('recovered')),
                'text': str(member.get('text') or ''),
                'edits': [dict(edit) for edit in member.get('edits') or []
                          if isinstance(edit, dict)],
            })
        if normalized:
            return normalized
    payload = payload if isinstance(payload, dict) else {}
    at = _notice_event_time(payload, row)
    return [{
        'at': at.isoformat() if at is not None else None,
        'seq': (payload.get('notice_event_seq')
                if type(payload.get('notice_event_seq')) is int else None),
        'intent_id': (payload.get('notice_intent_id')
                      if type(payload.get('notice_intent_id')) is int else None),
        'watermark': (payload.get('notice_event_watermark')
                      if type(payload.get('notice_event_watermark')) is int else None),
        'recovered': bool(payload.get('recovered_notice_intent')),
        'text': str(payload.get('text') or ''),
        'edits': [dict(edit) for edit in payload.get('edits') or []
                  if isinstance(edit, dict)],
    }]


def _member_time(member):
    return _payload_time(member, 'at')


def _edit_group_order_key(row):
    """Where an analyst-edit group sits in occurrence order: its
    earliest member edit, then that member's event stamp, then —
    only as a tiebreak — its row id. The row a group happens to
    sit on never orders it: when the 0-second deposit failed and
    was recovered after the 40/80 edits saved, regrouping put the
    (0,40) group on the fresh recovered row, a larger id than the
    (80) group's row, and row-id order sent (80) first."""
    payload = row.payload_json or {}
    first, _last = _edit_group_span(payload, row)
    seqs = [member['seq'] for member in _edit_group_members(payload, row)
            if type(member.get('seq')) is int]
    seq = min(seqs) if seqs else None
    return (first is None, first, seq is None,
            seq if seq is not None else 0, row.id)


def _notice_order_key(row):
    """Occurrence order inside one priority class: an edit group by
    its earliest edit, any other notice by its event time/stamp;
    the row id is only the final tiebreak, so a recovered notice
    keeps the place of the event it belongs to."""
    payload = row.payload_json or {}
    if _is_edit_notice(payload):
        return _edit_group_order_key(row)
    at = _notice_event_time(payload, row)
    seq = payload.get('notice_event_seq')
    seq = seq if type(seq) is int else None
    return (at is None, at, seq is None,
            seq if seq is not None else 0, row.id)


def _explicit_occurrence(row):
    """The occurrence stamp a notice itself carries — an edit
    group's anchor, any other notice's event time — or None for a
    row saved before stamps existed. The row's creation time is
    deliberately not an occurrence here: it is truncated to the
    database's precision and can be backdated by maintenance, so
    mixing it with a microsecond event stamp inverted notices
    staged inside the same second."""
    payload = row.payload_json or {}
    if _is_edit_notice(payload):
        anchor = _payload_time(payload, 'edit_group_first_at')
        if anchor is not None:
            return anchor
        # Only members actually recorded on the payload count; the
        # synthesized single member falls back to the row's creation
        # time, which is not an occurrence stamp.
        recorded = payload.get('edit_group_members')
        if isinstance(recorded, list):
            members = [_payload_time(member, 'at') for member in recorded
                       if isinstance(member, dict)]
            members = [at for at in members if at is not None]
            if members:
                return min(members)
    return _payload_time(payload, 'notice_event_at')


def _precedes(other, row):
    """True when ``other`` belongs before ``row`` in the sequence:
    occurrence decides every pairing — an edit group by its anchor,
    any other notice by its event time — whatever rows they happen
    to sit on, and the row id is only the final tiebreak. Judging
    only edit-versus-edit by occurrence left the same inversion
    alive beside a lifecycle notice: an earlier edit saved after a
    later target notice dropped that notice as superseded, and a
    later lifecycle notice on a smaller row was dropped by the
    earlier one it should have replaced. When either notice
    carries no occurrence stamp (saved before stamps existed) the
    established row order decides, never a creation-time guess."""
    other_at, row_at = _explicit_occurrence(other), _explicit_occurrence(row)
    if other_at is None or row_at is None:
        return other.id < row.id
    if other_at != row_at:
        return other_at < row_at
    return _notice_order_key(other) < _notice_order_key(row)


def _stamp_edit_group(payload, row=None):
    """Record a single edit notice's group anchor/members on its
    payload, so every later merge or regrouping judges the whole
    span. Already-grouped payloads are returned unchanged."""
    if not _is_edit_notice(payload) or payload.get('edit_group_members'):
        return payload
    first, last = _edit_group_span(payload, row)
    stamped = {**payload, 'edit_group_members': _edit_group_members(payload, row)}
    if first is not None:
        stamped['edit_group_first_at'] = first.isoformat()
    if last is not None:
        stamped['edit_group_last_at'] = last.isoformat()
    return stamped


def _edits_within_group_window(new_payload, old_payload,
                               new_row=None, old_row=None) -> bool:
    """Analyst edits group only while the merged notice's whole span
    — earliest anchor to latest edit — stays inside the 60-second
    window, on the successful-deposit path and in recovery alike.
    Comparing only against the surviving notice's latest edit slid
    the window: edits at 0/40/80 seconds merged pairwise into one
    notice spanning 80. Recovery enqueueing edits in one sweep does
    not move their occurrence together; unknown occurrence keeps the
    established grouping (recovered/saved rows carry a time)."""
    new_first, new_last = _edit_group_span(new_payload, new_row)
    old_first, old_last = _edit_group_span(old_payload, old_row)
    if None in (new_first, new_last, old_first, old_last):
        return True
    span = (max(new_last, old_last) - min(new_first, old_first)).total_seconds()
    return span <= ANALYST_EDIT_GROUP_SECONDS


def _deferred_until(payload, row=None):
    """When a confirmed-not-sent attempt's deferral (Retry-After or
    rejection spacing) expires for the content this notice carries.

    The deferral belongs to the covered edits, not only to the row
    Telegram refused: regrouping or merging those edits into another
    row must not make them sendable before it expires. The stamp
    travels in the payload once content moves; a row deferred before
    the stamp existed is judged by its own schedule."""
    until = _payload_time(payload, 'retry_deferred_until')
    if row is not None and (row.attempts or 0) > 0 \
            and isinstance(payload, dict) \
            and payload.get('retryable_confirmed'):
        due = _utc(row.next_attempt_at)
        if due is not None and (until is None or due > until):
            until = due
    return until


def _stamp_deferred_until(payload, until):
    """Carry a deferral expiry on a notice payload, never shortening
    one it already carries."""
    if until is None:
        return payload
    existing = _payload_time(payload, 'retry_deferred_until')
    if existing is not None and existing >= until:
        return payload
    return {**(payload or {}), 'retry_deferred_until': until.isoformat()}


def _sequence_exempt(payload):
    """Ordered/plan sequences publish every step; never supersede them."""
    return isinstance(payload, dict) and bool(
        payload.get('ordered_spot_notice') or payload.get('plan_event_id'))


def _ordered_spot_payload(payload):
    return isinstance(payload, dict) and payload.get('ordered_spot_notice') is True


def _is_ordered_spot_notice(row):
    return row.operation in _CHANNEL_NOTICE_OPERATIONS and _ordered_spot_payload(row.payload_json)


def _plan_notice_payload(payload):
    """A bound PLAN event step: an ordered sequence that publishes
    every step (activation, fills, targets, stop) and keeps each one
    standing. It is pinned to the card and single-send like a live
    notice, but it is NOT the scalar one-live-event notice: no
    predecessor link, no predecessor deletion, no supersede."""
    return isinstance(payload, dict) \
        and type(payload.get('plan_event_id')) is int \
        and payload['plan_event_id'] > 0


def _is_plan_channel_notice(row):
    return row.operation in _CHANNEL_NOTICE_OPERATIONS \
        and _plan_notice_payload(row.payload_json)


def _is_live_channel_notice(row):
    return row.operation in _CHANNEL_NOTICE_OPERATIONS \
        and not _ordered_spot_payload(row.payload_json) \
        and not _plan_notice_payload(row.payload_json)


def _valid_post_id(value):
    return type(value) is int and value > 0


def _decimal_or_none(value):
    try:
        from decimal import Decimal
        number = Decimal(str(value))
    except Exception:
        return None
    return number if number.is_finite() else None


class PublicationOutboxService:
    """Durable Telegram publication ledger and retry processor."""

    # Pinned lease: a PROCESSING row untouched for this long belongs to a crashed worker and is re-queued.
    PROCESSING_LEASE_SECONDS = 600.0
    # Seconds to wait before each re-attempt of a failed SENT ledger write (the first write runs at once).
    # Telegram already accepted the message at that point, so a failed write is retried in place rather than
    # falling into the send-failure path (which would re-send). The pause gives a transient DB blip time to pass.
    SENT_WRITE_RETRY_DELAYS = (0.5, 1.0)

    def __init__(
        self,
        repo: Any,
        notifier: Any,
        max_attempts: int | None = None,
        processing_lease_seconds: float = PROCESSING_LEASE_SECONDS,
        shadow_grace_seconds: float = 3600.0,
        pickup_trace_lab_channel: int | None = None,
    ):
        self.repo = repo
        self.notifier = notifier
        self.max_attempts = max_attempts
        # A PROCESSING row untouched for this long belongs to a crashed worker and is re-queued.
        self.processing_lease_seconds = processing_lease_seconds
        # A delivery for a shadow (not yet activated) recommendation waits at most this long.
        self.shadow_grace_seconds = shadow_grace_seconds
        self._stop_event = asyncio.Event()
        self._channel_locks = {}
        self._worker_task: Optional[asyncio.Task] = None
        self._worker_loop: Optional[asyncio.AbstractEventLoop] = None
        self._due_signal: Optional[asyncio.Event] = None
        self._next_uncertain_reconcile_at = 0.0
        self._pickup_trace = (PickupTrace(pickup_trace_lab_channel)
                              if type(pickup_trace_lab_channel) is int and pickup_trace_lab_channel < 0 else None)

    def wake(self) -> None:
        """Public pickup nudge for durable rows inserted by another
        governed path (owner ops sweep) after its commit."""
        self._notify_committed_insert()

    def _notify_committed_insert(self) -> None:
        # Core producers share this worker; SQLAlchemy may commit in a worker thread.
        loop, signal = self._worker_loop, self._due_signal
        if loop is not None and signal is not None:
            try:
                loop.call_soon_threadsafe(signal.set)
            except RuntimeError:
                logger.debug("Publication outbox wake skipped: worker loop closed; startup will reconcile")

    @staticmethod
    def _key(recommendation_id: int, channel_id: int, operation: str, event_key: str) -> str:
        return (
            f"recommendation:{recommendation_id}:channel:{channel_id}:"
            f"operation:{operation}:event:{event_key}"
        )

    def _ensure_channel_refs(
        self,
        session: Session,
        recommendation_id: int,
        channel_ids: Iterable[int],
    ) -> None:
        """Create one stable local recommendation reference per canonical channel."""
        for channel_id in sorted({int(value) for value in channel_ids}):
            IdentityService.ensure_channel_ref(session, recommendation_id, channel_id)

    @staticmethod
    def _original_live_post(session: Session, recommendation_id: int, channel_id: int) -> tuple[int, int] | None:
        # The legacy table does not enforce uniqueness for this pair. Ambiguous bindings
        # fail closed, but must not throw inside the financial event's transaction.
        if type(channel_id) is not int or channel_id >= 0:
            return None
        candidates = session.query(PublishedMessage.telegram_message_id).filter_by(
            recommendation_id=recommendation_id, telegram_channel_id=channel_id,
        ).limit(2).all()
        if len(candidates) != 1 or not _valid_post_id(candidates[0][0]):
            return None
        original_id = candidates[0][0]
        sent_creates = session.query(PublicationDelivery.id, PublicationDelivery.telegram_message_id).filter_by(
            recommendation_id=recommendation_id, telegram_channel_id=channel_id,
            operation=PublicationDeliveryOperation.CREATE.value, status=PublicationDeliveryStatus.SENT.value,
        ).limit(2).all()
        if len(sent_creates) == 1 and sent_creates[0][1] == original_id:
            return sent_creates[0][0], original_id
        # A completed replacement card (edit bound / deleted-card repair)
        # is the one live anchor; its delivery row is the binding proof.
        replacements = session.query(PublicationDelivery.id).filter_by(
            recommendation_id=recommendation_id, telegram_channel_id=channel_id,
            operation=REPLACE, status=PublicationDeliveryStatus.SENT.value,
            telegram_message_id=original_id,
        ).limit(2).all()
        if len(replacements) == 1:
            return replacements[0][0], original_id
        return None

    @staticmethod
    def _repair_plan_card_binding(session, recommendation_id, channel_id):
        """Rebind PublishedMessage to the standing sent plan card.

        A plan UPDATE resolves its exact card through the published
        binding; a missing or stale binding (message id of a card that
        no longer stands) made every edit fail until the 600-second
        bound replaced the card instead of editing it. The newest SENT
        CREATE/REPLACE row is the standing card by construction — a
        replacement supersedes its original — so its recorded message
        id repairs the binding. Ambiguous duplicate bindings and a
        channel with no sent card stay unresolved (None): the caller
        fails named, never edits a guessed message."""
        if type(channel_id) is not int or channel_id >= 0:
            return None
        standing = session.query(PublicationDelivery).filter(
            PublicationDelivery.recommendation_id == recommendation_id,
            PublicationDelivery.telegram_channel_id == channel_id,
            PublicationDelivery.operation.in_(
                (PublicationDeliveryOperation.CREATE.value, REPLACE)),
            PublicationDelivery.status == PublicationDeliveryStatus.SENT.value,
            PublicationDelivery.telegram_message_id > 0,
        ).order_by(PublicationDelivery.id.desc()).first()
        if standing is None:
            return None
        bindings = session.query(PublishedMessage).filter_by(
            recommendation_id=recommendation_id,
            telegram_channel_id=channel_id).limit(2).all()
        if len(bindings) > 1:
            return None
        if not bindings:
            session.add(PublishedMessage(
                recommendation_id=recommendation_id,
                telegram_channel_id=channel_id,
                telegram_message_id=standing.telegram_message_id))
        elif bindings[0].telegram_message_id != standing.telegram_message_id:
            bindings[0].telegram_message_id = standing.telegram_message_id
        session.flush()
        from capitalguard.application.services.plan_source_access import (
            resolve_plan_source)
        return resolve_plan_source(
            session, message_scope=(recommendation_id, channel_id,
                                    standing.telegram_message_id))

    @staticmethod
    def _plan_notice_text(session, recommendation_id, revision, payload, event_key):
        if event_key == f'expired:{recommendation_id}':
            expired = (session.query(RecommendationEvent)
                       .filter_by(recommendation_id=recommendation_id, event_type='EXPIRED')
                       .order_by(RecommendationEvent.id.desc()).first())
            if expired is None:
                return None
            identity = session.query(Recommendation.asset, Recommendation.side).filter(
                Recommendation.id == recommendation_id).one_or_none()
            asset, side = identity if identity else (None, None)
            return event_line('⌛', asset, side,
                              'انتهت صلاحية التوصية دون دخول · لا نتيجة')
        event_id = payload.get('plan_event_id') if isinstance(payload, dict) else None
        if not _valid_post_id(event_id) or event_key != f'plan-event:{event_id}' or _ordered_spot_payload(payload):
            return None
        row = session.query(RecommendationEvent).filter_by(id=event_id, recommendation_id=recommendation_id).one_or_none()
        data = row.event_data if row is not None else None
        if (not isinstance(data, dict) or data.get('mode') != 'NATIVE_PLAN'
                or data.get('revision') != revision):
            return None
        if row.event_type == 'PLAN_EVIDENCE_HELD':
            # Owner-only (2026-12-30 08:04): system gaps never reach
            # the channel/analyst/follower, including operations
            # queued by an older build.
            return None
        if not isinstance(data.get('plan_effect'), dict):
            return None
        effect = data['plan_effect']
        position = effect.get('position')
        if type(position) is not int or position < 0:
            return None
        identity = session.query(Recommendation.asset, Recommendation.side).filter(
            Recommendation.id == recommendation_id).one_or_none()
        asset, side = identity if identity else (None, None)
        weighted = data.get('weighted_price_return_pct')
        _result_label = ('النتيجة على رأس المال المخطط'
                         if data.get('result_capital_basis') == 'PLANNED' else 'النتيجة')
        result_suffix = f' · {_result_label} {face_percent(weighted)}' if weighted is not None else ''
        # Remaining size truth on the one line: funded share for fills,
        # 100 minus cumulative closed shares for exits.
        if effect.get('kind') == 'FILL':
            remaining = _decimal_or_none(data.get('funded_share'))
        elif _decimal_or_none(data.get('notice_remaining_pct')) is not None:
            # Governing recorded remainder (a STOP closes all that remains,
            # even though its close_share is undeclared by design).
            remaining = _decimal_or_none(data.get('notice_remaining_pct'))
        else:
            closed = Decimal('0')
            for ev in (session.query(RecommendationEvent)
                       .filter(RecommendationEvent.recommendation_id == recommendation_id,
                               RecommendationEvent.id <= row.id,
                               RecommendationEvent.event_type.in_(('PARTIAL', 'FINAL_CLOSE')))
                       .all()):
                ev_effect = (ev.event_data or {}).get('plan_effect') or {}
                share = _decimal_or_none(ev_effect.get('close_share'))
                if share is not None:
                    closed += share
                elif ev_effect.get('kind') == 'STOP':
                    closed = Decimal('100')
            remaining = Decimal('100') - closed
        _denominator = 'من رأس المال المخطط' if effect.get('kind') == 'FILL' else 'من الحجم المموّل'
        _funded = _decimal_or_none(data.get('funded_share'))
        _funding_suffix = (f' · الممول {face_share(_funded)} · غير الممول {face_share(Decimal(100) - _funded)} من المخطط'
                           if _funded is not None and face_share(_funded) else '')
        remaining_suffix = (f' · الحجم المتبقي {face_share(remaining)} {_denominator}'
                            if remaining is not None and face_share(remaining) else '')
        _basis = data.get('result_basis') or data.get('last_exit_basis')
        _basis_ar = {'EXITS_INCOMPLETE': 'عائد سعري لآخر خروج فقط',
                     'LAST_EXIT_ONLY': 'عائد سعري لآخر خروج فقط',
                     'WEIGHTED_EXITS': 'عائد سعري بأسعار الخروج بحسب حصة كل جزء مغلق'}.get(_basis)
        basis_suffix = f' · الأساس: {_basis_ar}' if _basis_ar else ''
        if row.event_type == 'PARTIAL':
            _last = _decimal_or_none(data.get('last_exit_price_return_pct'))
            _share = face_share(effect.get('close_share'))
            if _last is not None:
                basis_suffix += f' · عائد آخر خروج {face_percent(_last)}'
            if _share:
                basis_suffix += f' · حصة الجزء المغلق {_share}'
        if row.event_type in ('ACTIVATED', 'ENTRY_LEG_FILLED') and effect.get('kind') == 'FILL':
            leg = effect.get('leg')
            if type(leg) is not int or not 0 <= leg < 12:
                return None
            if leg > 0 and _decimal_or_none(data.get('funded_share')) == 100:
                return event_line('⚖️', asset, side,
                                  f"اكتمل الدخول عند متوسط {face_price(data.get('entry_basis'))}" + remaining_suffix + _funding_suffix)
            if row.event_type == 'ACTIVATED':
                return event_line('▶️', asset, side,
                                  f"تفعّلت التوصية عند {face_price(effect.get('price'))}" + remaining_suffix + _funding_suffix)
            return event_line('🪜', asset, side,
                              f"تفعّلت دفعة الدخول {leg + 1} عند {face_price(effect.get('price'))}" + remaining_suffix + _funding_suffix)
        if row.event_type in ('PARTIAL', 'FINAL_CLOSE') and effect.get('kind') == 'TARGET':
            target = effect.get('target')
            if type(target) is not int or target < 1:
                return None
            if row.event_type == 'FINAL_CLOSE':
                return event_line('🏆', asset, side, 'أُغلقت عند الهدف الأخير' + result_suffix + basis_suffix + remaining_suffix + _funding_suffix)
            return event_line('✅', asset, side,
                              f"تحقّق الهدف {target} عند {face_price(effect.get('price'))}" + basis_suffix + remaining_suffix + _funding_suffix)
        if row.event_type in ('PARTIAL', 'FINAL_CLOSE') and effect.get('kind') == 'STOP':
            prior_partial = session.query(RecommendationEvent.id).filter(
                RecommendationEvent.recommendation_id == recommendation_id,
                RecommendationEvent.event_type == 'PARTIAL',
                RecommendationEvent.id < row.id).first() is not None
            phrase = ('أُغلق المتبقي عند الوقف' if prior_partial
                      else 'أُغلقت عند الوقف' if row.event_type == 'FINAL_CLOSE'
                      else 'أُغلق جزء عند الوقف')
            return event_line('🛑', asset, side, phrase + result_suffix + basis_suffix + remaining_suffix + _funding_suffix)
        return None

    def enqueue_operation(
        self,
        session: Session,
        recommendation_id: int,
        channel_ids: Iterable[int],
        operation: str,
        event_key: str,
        payload: Optional[Dict[str, Any]] = None,
        *, wake_worker: bool = True, measure_pickup: bool = False,
        user_trade_id: Optional[int] = None,
    ) -> List[PublicationDelivery]:
        cohort = session.query(Recommendation.native_acceptance_revision, Recommendation.native_order_kind, Recommendation.entry_plan_terms).filter(
            Recommendation.id == recommendation_id
        ).one_or_none()
        if cohort is not None and is_native_spot_paper_revision(cohort[0]):
            return []
        if cohort is not None and cohort[1] == 'PLAN':
            if reviewed_plan_terms(cohort[1], cohort[0], cohort[2]) is None:
                return []
            if operation not in (PublicationDeliveryOperation.CREATE.value, PublicationDeliveryOperation.UPDATE.value, REPLACE, DELIVERY_ALERT, PublicationDeliveryOperation.FOLLOWER_NOTICE.value, *_PRIVATE_POST_ALERTS):
                if operation != PublicationDeliveryOperation.REPLY.value or not self._plan_notice_text(
                        session, recommendation_id, cohort[0], payload, event_key):
                    return []
        normalized_channel_ids = sorted({int(value) for value in channel_ids})
        if operation not in {PublicationDeliveryOperation.FOLLOWER_NOTICE.value, DELIVERY_ALERT, *_PRIVATE_POST_ALERTS}:
            self._ensure_channel_refs(session, recommendation_id, normalized_channel_ids)
        deliveries: List[PublicationDelivery] = []
        plan_notice = operation in _CHANNEL_NOTICE_OPERATIONS \
            and _plan_notice_payload(payload)
        live_notice = operation in _CHANNEL_NOTICE_OPERATIONS \
            and not _ordered_spot_payload(payload) and not plan_notice
        # Plan steps keep the lifecycle-notice key segment their
        # sequence guard and existing rows already use; only their
        # predecessor-deletion semantics differ.
        pinned_notice = live_notice or plan_notice
        for channel_id in normalized_channel_ids:
            key = self._key(recommendation_id, channel_id, _LIVE_NOTICE_KEY if pinned_notice else operation, event_key)
            delivery = session.query(PublicationDelivery).filter_by(idempotency_key=key).one_or_none()
            if delivery is None and pinned_notice:
                # A pre-upgrade delivery for the same channel/event must never be re-enqueued.
                prior_keys = [self._key(recommendation_id, channel_id, op, event_key) for op in _CHANNEL_NOTICE_OPERATIONS]
                prior = session.query(PublicationDelivery).filter(PublicationDelivery.idempotency_key.in_(prior_keys)).all()
                delivery = next((item for item in prior
                                 if _is_live_channel_notice(item)
                                 or _is_plan_channel_notice(item)), None)
            if delivery is None:
                delivery_payload = {k: v for k, v in (payload or {}).items() if k != 'outbox_timing'}
                delivery_payload.setdefault('priority', _notice_priority(operation, delivery_payload))
                if (delivery_payload.get('supersede_scope')
                        or _is_edit_notice(delivery_payload)
                        or pinned_notice or operation == 'UPDATE') \
                        and _notice_event_time(delivery_payload) is None:
                    # Occurrence stamp for a notice staged in its
                    # event's transaction; a recovered notice carries
                    # its original event time and is never restamped.
                    # Channel notices carry it too, so sequence order
                    # beside an edit group is judged by occurrence,
                    # never by which row was saved first.
                    delivery_payload['notice_event_at'] = (
                        datetime.now(timezone.utc).isoformat())
                if delivery_payload.get('supersede_scope'):
                    # Financial-event order, stamped at staging: a notice
                    # recovered later is judged by the event it belongs
                    # to, never by its (newer) delivery row id.
                    seq = self._derive_notice_event_seq(
                        session, delivery_payload, recommendation_id, user_trade_id)
                    if type(seq) is int:
                        delivery_payload['notice_event_seq'] = seq
                if pinned_notice:
                    # Only the persisted channel binding can set this pin; never take it from callers.
                    source = self._original_live_post(session, recommendation_id, channel_id)
                    create_id, post_id = source if source is not None else (None, None)
                    delivery_payload = {**delivery_payload, 'lifecycle_reply_to': post_id,
                                        'lifecycle_reply_create_id': create_id}
                if live_notice:
                    # Link this live event to its predecessor: after this
                    # notice is confirmed, the predecessor is deleted if it
                    # is still inside Telegram's 48-hour window. A predecessor
                    # still in flight (claimed, message id not yet recorded)
                    # is the predecessor too: linking only to the last SENT
                    # row would leave both cards standing once it lands.
                    previous = self._previous_live_link(session, recommendation_id, channel_id)
                    if previous is not None:
                        delivery_payload['previous_live_delivery_id'] = previous[0]
                        if previous[1] is not None:
                            delivery_payload['previous_live_message_id'] = previous[1]
                            delivery_payload['previous_live_sent_at'] = previous[2]
                delivery = PublicationDelivery(
                    recommendation_id=recommendation_id,
                    # Stamped at creation, before supersede runs: a
                    # follower notice names its trade from the first
                    # moment, so supersede can see the trade's saved
                    # notices (stamping after supersede hid them).
                    user_trade_id=user_trade_id,
                    telegram_channel_id=channel_id,
                    operation=operation,
                    status=PublicationDeliveryStatus.PENDING.value,
                    idempotency_key=key,
                    payload_json=delivery_payload,
                    next_attempt_at=datetime.now(timezone.utc),
                )
                session.add(delivery)
                session.flush()
                self._supersede_unpublished(session, delivery)
                if _is_edit_notice(delivery_payload):
                    # Analyst edits group for a proven 60-second window
                    # anchored at the group's earliest edit: the merged
                    # before/after notice is due 60 seconds after that
                    # anchor, never 60 seconds after its latest edit
                    # (a later edit joining the group does not push the
                    # send out, and one past the anchor starts its own
                    # group). A recovered edit whose window already
                    # elapsed is due at once, ordered by occurrence
                    # against any separate edit recovered beside it.
                    now = datetime.now(timezone.utc)
                    anchor, _last = _edit_group_span(delivery.payload_json,
                                                     delivery)
                    due = (anchor + timedelta(
                        seconds=ANALYST_EDIT_GROUP_SECONDS)
                        if anchor is not None else now + timedelta(
                            seconds=ANALYST_EDIT_GROUP_SECONDS))
                    delivery.next_attempt_at = min(
                        due, now + timedelta(seconds=ANALYST_EDIT_GROUP_SECONDS))
                    # Content merged/regrouped in from a deferred
                    # notice keeps that deferral: the grouping due
                    # never makes a covered edit sendable early.
                    deferred = _deferred_until(delivery.payload_json)
                    if deferred is not None \
                            and deferred > delivery.next_attempt_at:
                        delivery.next_attempt_at = deferred
                if wake_worker:
                    probe = self._pickup_trace
                    pickup = ((delivery.id, pickup_stamp()) if probe and live_notice and measure_pickup
                              and operation in ('REPLY', 'CLOSE') and probe.wants(channel_id) else None)
                    _wake_on_outer_commit(session, self, pickup)
            elif user_trade_id is not None and delivery.user_trade_id is None:
                delivery.user_trade_id = user_trade_id
                session.flush()
            deliveries.append(delivery)
        return deliveries

    @staticmethod
    def _derive_notice_event_seq(session, payload, recommendation_id, user_trade_id):
        """The financial event this scoped private notice belongs to, as
        an ordering mark inside its supersede scope: an explicit seq
        from the caller wins, then a plan event id, then the latest
        financial event of the trade (trade scope) or recommendation
        (analyst scopes) in this same transaction. Intent rows are not
        financial events and never count. None when no event exists yet
        (ordering then falls back to the delivery-id watermark)."""
        seq = (payload or {}).get('notice_event_seq')
        if type(seq) is int:
            return seq
        seq = (payload or {}).get('plan_event_id')
        if type(seq) is int:
            return seq
        scope = str((payload or {}).get('supersede_scope') or '')
        # The event row may still be unflushed in this transaction
        # (production sessions do not autoflush); flushing here is the
        # same flush the delivery insert below would perform.
        session.flush()
        if scope.startswith('trade:'):
            trade_id = user_trade_id
            if type(trade_id) is not int:
                try:
                    trade_id = int(scope.split(':', 1)[1])
                except (ValueError, IndexError):
                    return None
            return session.query(func.max(UserTradeEvent.id)).filter(
                UserTradeEvent.user_trade_id == trade_id,
                UserTradeEvent.event_type != 'PRIVATE_NOTICE_INTENT',
            ).scalar()
        if scope.startswith(('analyst:', 'analyst-edit:')) and recommendation_id is not None:
            return session.query(func.max(RecommendationEvent.id)).filter(
                RecommendationEvent.recommendation_id == recommendation_id,
                RecommendationEvent.event_type != 'PRIVATE_NOTICE_INTENT',
            ).scalar()
        return None

    def enqueue_create_deliveries(
        self,
        session: Session,
        recommendation_id: int,
        channel_ids: Iterable[int],
        *, wake_worker: bool = True,
    ) -> List[PublicationDelivery]:
        return self.enqueue_operation(
            session,
            recommendation_id,
            channel_ids,
            PublicationDeliveryOperation.CREATE.value,
            event_key="initial", wake_worker=wake_worker,
        )

    @staticmethod
    def _latest_sent_live_notice(session, recommendation_id, channel_id,
                                 *, before_row=None):
        """The standing predecessor of ``before_row``: the latest sent
        live notice that occurred before it. Occurrence, not row id,
        bounds the search — the (0,40) group recovered onto a larger
        row is still the (80) group's predecessor, and a successor
        that already sent is never this notice's predecessor to
        delete, whatever row it sits on."""
        rows = session.query(PublicationDelivery).filter(
            PublicationDelivery.recommendation_id == recommendation_id,
            PublicationDelivery.telegram_channel_id == channel_id,
            PublicationDelivery.operation.in_(_CHANNEL_NOTICE_OPERATIONS),
            PublicationDelivery.status == PublicationDeliveryStatus.SENT.value,
        ).all()
        candidates = []
        for row in rows:
            if before_row is not None and (row.id == before_row.id
                                           or not _precedes(row, before_row)):
                continue
            if _ordered_spot_payload(row.payload_json) \
                    or _plan_notice_payload(row.payload_json):
                continue
            message_id = (row.payload_json or {}).get('telegram_reply_message_id')
            if _valid_post_id(message_id):
                candidates.append(row)
        if not candidates:
            return None
        row = max(candidates, key=_notice_order_key)
        message_id = (row.payload_json or {}).get('telegram_reply_message_id')
        sent_at = _utc(row.sent_at) or _utc(row.created_at)
        return row.id, message_id, sent_at.isoformat() if sent_at else None

    @staticmethod
    def _previous_live_link(session, recommendation_id, channel_id):
        """The live event this one replaces: the newest earlier live notice
        that is SENT, or still in flight after a claim (its message id is
        resolved at delete time). Rows confirmed not sent / never attempted
        will be superseded by this enqueue, so they are skipped."""
        rows = session.query(PublicationDelivery).filter(
            PublicationDelivery.recommendation_id == recommendation_id,
            PublicationDelivery.telegram_channel_id == channel_id,
            PublicationDelivery.operation.in_(_CHANNEL_NOTICE_OPERATIONS),
        ).order_by(PublicationDelivery.id.desc()).limit(20).all()
        for row in rows:
            if _ordered_spot_payload(row.payload_json) \
                    or _plan_notice_payload(row.payload_json):
                continue
            if row.status == PublicationDeliveryStatus.SENT.value:
                message_id = (row.payload_json or {}).get('telegram_reply_message_id')
                if _valid_post_id(message_id):
                    sent_at = _utc(row.sent_at) or _utc(row.created_at)
                    return row.id, message_id, sent_at.isoformat() if sent_at else None
                continue
            if (row.status == PublicationDeliveryStatus.PROCESSING.value
                    and (row.attempts or 0) > 0):
                return row.id, None, None
        return None

    @staticmethod
    def _group_payload(base_payload, members):
        """One grouped analyst-edit notice rebuilt from its member
        edits in occurrence order: first before, last after, per
        field; the window anchor is the earliest member and the
        order stamps are the latest member's, so the same members
        always rebuild the same notice whichever path grouped them."""
        members = sorted(
            members,
            key=lambda member: (_member_time(member) is None,
                                _member_time(member),
                                member.get('seq') or 0))
        merged = {}
        order = []
        for member in members:
            for edit in member.get('edits') or []:
                if not isinstance(edit, dict) or not edit.get('field'):
                    continue
                field = edit['field']
                if field not in merged:
                    merged[field] = dict(edit)
                    order.append(field)
                else:
                    merged[field]['after'] = edit.get('after')
                    if edit.get('label'):
                        merged[field]['label'] = edit['label']
        edits = [merged[field] for field in order]
        payload = {**(base_payload or {}),
                   'edit_group_members': [
                       {key: value for key, value in member.items()
                        if not key.startswith('_')}
                       for member in members]}
        payload.pop('superseded_by', None)
        times = [at for at in (_member_time(member) for member in members)
                 if at is not None]
        if times:
            payload['edit_group_first_at'] = min(times).isoformat()
            payload['edit_group_last_at'] = max(times).isoformat()
            payload['notice_event_at'] = max(times).isoformat()
        seqs = [member['seq'] for member in members
                if type(member.get('seq')) is int]
        if seqs:
            payload['notice_event_seq'] = max(seqs)
            latest = max(members, key=lambda member: member.get('seq') or 0)
            if type(latest.get('intent_id')) is int:
                payload['notice_intent_id'] = latest['intent_id']
            else:
                payload.pop('notice_intent_id', None)
        else:
            payload.pop('notice_event_seq', None)
            payload.pop('notice_intent_id', None)
        watermarks = [member['watermark'] for member in members
                      if type(member.get('watermark')) is int]
        if watermarks:
            payload['notice_event_watermark'] = max(watermarks)
        else:
            payload.pop('notice_event_watermark', None)
        if any(member.get('recovered') for member in members):
            payload['recovered_notice_intent'] = True
        else:
            payload.pop('recovered_notice_intent', None)
        if not edits:
            payload['text'] = str(members[-1].get('text')
                                  or payload.get('text') or '')
            return payload
        phrases = []
        for edit in edits:
            if edit.get('before') is not None and edit.get('after') is not None:
                phrases.append(f"{edit.get('label') or edit['field']} من {edit['before']} إلى {edit['after']}")
            else:
                phrases.append(str(edit.get('label') or edit['field']))
        text = str(members[-1].get('text') or payload.get('text') or '')
        head = text.split(' — ')[0] if ' — ' in text else text
        payload['edits'] = edits
        payload['text'] = f"{head} — {' · '.join(phrases)}"
        return payload

    @classmethod
    def _merge_edit_payloads(cls, new_payload, old_payload):
        """Merge two edit notices into one anchored group, keeping
        every member edit so the group can be regrouped exactly if
        an older edit arrives later."""
        members = (_edit_group_members(old_payload)
                   + _edit_group_members(new_payload))
        merged = cls._group_payload(new_payload, members)
        # A deferral covering either side covers the merged notice.
        stamps = [stamp for stamp in (
            _payload_time(new_payload, 'retry_deferred_until'),
            _payload_time(old_payload, 'retry_deferred_until'))
            if stamp is not None]
        return _stamp_deferred_until(merged, max(stamps) if stamps else None)

    @staticmethod
    def _scope_family_matches(scope, other, *, newer: bool) -> bool:
        """Same supersede audience: identical scope, plus the two
        established analyst lifecycle/edit directions — a lifecycle
        notice replaces a still-grouping edit (older check), and a
        recovered edit is stale beside a later lifecycle notice
        (newer check). An edit never replaces a financial notice."""
        if other == scope:
            return True
        scope, other = str(scope or ''), str(other or '')
        if newer:
            return (scope.startswith('analyst-edit:')
                    and other == 'analyst:' + scope[len('analyst-edit:'):])
        return (scope.startswith('analyst:')
                and other == 'analyst-edit:' + scope[len('analyst:'):])

    @classmethod
    def _is_newer_notice_event(cls, row, delivery, scope, seq, watermark) -> bool:
        """True when an already-saved same-scope row belongs to a later
        financial event than this delivery, so this delivery must not
        be sent as the newest. Judged by the financial-event stamp;
        the delivery-id watermark is only the fallback for rows saved
        before the stamp existed."""
        row_payload = row.payload_json or {}
        if not cls._scope_family_matches(scope, row_payload.get('supersede_scope'), newer=True):
            return False
        row_seq = row_payload.get('notice_event_seq')
        if seq is not None and type(row_seq) is int:
            if row_seq != seq:
                return row_seq > seq
            # Same financial event: two recovered intents order by
            # their intent rows; a normally saved same-event notice
            # after the watermark is the live copy of this event.
            row_intent = row_payload.get('notice_intent_id')
            intent = (delivery.payload_json or {}).get('notice_intent_id')
            if type(row_intent) is int and type(intent) is int:
                return row_intent > intent
            return (type(watermark) is int and row.id > watermark
                    and not row_payload.get('recovered_notice_intent'))
        if type(watermark) is int and row.id <= watermark:
            return False
        # A legacy row without the sequence stamp (and, for a trade,
        # without the linkage column) may predate this event while its
        # id sits past a watermark that never counted it. Occurrence
        # decides then: saved at or before this event it is the older
        # notice, saved after it it is genuinely the newer one.
        event_at = _notice_event_time(delivery.payload_json)
        row_at = _utc(row.created_at)
        if event_at is not None and row_at is not None:
            return row_at > event_at
        return type(watermark) is int and row.id > watermark

    @classmethod
    def _is_older_notice_event(cls, row, delivery, scope, seq, watermark) -> bool:
        """True when a pending same-scope row belongs to an earlier
        financial event than this delivery and may be superseded by
        it — including a row recovered earlier in this same sweep,
        whose delivery id is past this event's watermark."""
        row_payload = row.payload_json or {}
        if not cls._scope_family_matches(scope, row_payload.get('supersede_scope'), newer=False):
            return False
        row_seq = row_payload.get('notice_event_seq')
        if seq is not None and type(row_seq) is int:
            if row_seq != seq:
                return row_seq < seq
            row_intent = row_payload.get('notice_intent_id')
            intent = (delivery.payload_json or {}).get('notice_intent_id')
            if type(row_intent) is int and type(intent) is int:
                return row_intent < intent
            # Same event, no intent order: a recovered delivery only
            # replaces rows that already existed at its event.
            return type(watermark) is not int or row.id <= watermark
        if type(watermark) is int and row.id <= watermark:
            return True
        # Mirror of the newer check for a stamp-less legacy row past
        # the watermark: occurrence, not row id, decides whether it
        # already existed at this event.
        event_at = _notice_event_time(delivery.payload_json)
        row_at = _utc(row.created_at)
        if event_at is not None and row_at is not None:
            return row_at <= event_at
        if type(watermark) is int:
            return row.id <= watermark
        return True

    def _regroup_pending_edits(self, session, delivery, scope, seq, watermark):
        """Regroup this analyst edit with the still-pending edit
        notices of its scope onto the one anchored partition: sort
        every member edit by occurrence, anchor each group at its
        earliest edit, and admit edits only while the span from the
        anchor stays inside 60 seconds.

        The partition therefore does not depend on arrival order:
        edits at 0/40/80 seconds group as (0,40) and (80) whether
        every deposit succeeded, every deposit failed and recovered,
        or the first deposit failed while 40/80 already grouped
        together and the recovered 0 must take the 40 back. Only
        pending notices Telegram has not been asked to send (or has
        confirmed rejected) are rewritten, by CAS under a savepoint;
        a sent/attempted notice is never rewritten, a newer
        lifecycle notice keeps the established stale rule (the
        caller falls through), and any doubt falls through to the
        established merge/separate paths unchanged."""
        payload = delivery.payload_json or {}
        if not _is_edit_notice(payload) \
                or not str(scope or '').startswith('analyst-edit:'):
            return False
        rec_id = delivery.recommendation_id
        if rec_id is None:
            try:
                rec_id = int(str(scope).rsplit(':', 1)[1])
            except (ValueError, IndexError) as exc:
                _log_swallowed(logger, 'publication_outbox:regroup_scope_parse',
                               exc, level=logging.DEBUG)
                return False
        audience = session.query(PublicationDelivery).filter(
            PublicationDelivery.id != delivery.id,
            PublicationDelivery.telegram_channel_id == delivery.telegram_channel_id,
            PublicationDelivery.operation == delivery.operation,
            PublicationDelivery.user_trade_id.is_(None),
            PublicationDelivery.recommendation_id == rec_id,
        )
        if seq is not None or type(watermark) is int:
            # A newer lifecycle notice stales this edit; regrouping
            # must not resurrect it beside that notice.
            for row in audience.filter(
                    PublicationDelivery.id < delivery.id).all():
                if _sequence_exempt(row.payload_json) \
                        or _is_edit_notice(row.payload_json):
                    continue
                if self._is_newer_notice_event(row, delivery, scope, seq,
                                               watermark):
                    return False
        candidates = []
        for row in audience.filter(
                PublicationDelivery.status.in_(
                    (PublicationDeliveryStatus.PENDING.value,
                     PublicationDeliveryStatus.RETRY.value))).all():
            row_payload = row.payload_json or {}
            if row_payload.get('supersede_scope') != scope \
                    or not _is_edit_notice(row_payload) \
                    or _sequence_exempt(row_payload):
                continue
            if (row.attempts or 0) > 0 \
                    and not row_payload.get('retryable_confirmed'):
                continue
            members = _edit_group_members(row_payload, row)
            if any(_member_time(member) is None for member in members):
                return False
            for member in members:
                member['_source'] = row.id
            candidates.append((row, members))
        own_members = _edit_group_members(payload, delivery)
        if any(_member_time(member) is None for member in own_members):
            return False
        for member in own_members:
            member['_source'] = delivery.id

        def _interval(members):
            times = [_member_time(member) for member in members]
            return min(times), max(times)

        # Only the chain connected to this edit regroups; a far-apart
        # pending group keeps its row, payload and due untouched.
        connected = []
        reach = [_interval(own_members)]
        remaining = list(candidates)
        progressed = True
        while progressed:
            progressed = False
            for entry in list(remaining):
                first, last = _interval(entry[1])
                if any(first <= known_last + timedelta(
                        seconds=ANALYST_EDIT_GROUP_SECONDS)
                        and known_first <= last + timedelta(
                            seconds=ANALYST_EDIT_GROUP_SECONDS)
                        for known_first, known_last in reach):
                    connected.append(entry)
                    reach.append((first, last))
                    remaining.remove(entry)
                    progressed = True
        if not connected:
            return False
        members = sorted(
            own_members + [member for _row, group in connected
                           for member in group],
            key=lambda member: (_member_time(member), member.get('seq') or 0))
        groups = []
        for member in members:
            if groups and (_member_time(member) - _member_time(
                    groups[-1][0])).total_seconds() \
                    <= ANALYST_EDIT_GROUP_SECONDS:
                groups[-1].append(member)
            else:
                groups.append([member])
        rows = [delivery] + [row for row, _group in sorted(
            connected, key=lambda entry: _interval(entry[1])[0])]
        if len(groups) > len(rows):
            return False
        own_group = next(index for index, group in enumerate(groups)
                         if any(member['_source'] == delivery.id
                                for member in group))
        assignment = {own_group: delivery}
        spare_rows = [row for row in rows if row is not delivery]
        for index in range(len(groups)):
            if index not in assignment:
                assignment[index] = spare_rows.pop(0)
        group_row_id = {index: row.id for index, row in assignment.items()}
        # A deferral covering a member edit covers whichever group
        # the partition moves it into: regrouping a deferred (40,80)
        # notice around a recovered 0 must not let the 40 ride the
        # fresh recovered row out before the deferral expires. The
        # stamp is recomputed from the members' sources, so a group
        # receiving no covered edit inherits no deferral from the
        # row it happens to reuse.
        source_deferred = {delivery.id: _deferred_until(payload, delivery)}
        for row, _group in connected:
            source_deferred[row.id] = _deferred_until(row.payload_json, row)

        def _group_deferred(group):
            stamps = [source_deferred[member['_source']] for member in group
                      if source_deferred.get(member['_source']) is not None]
            return max(stamps) if stamps else None

        def _group_payload_deferred(base, group):
            grouped = self._group_payload(base, group)
            grouped.pop('retry_deferred_until', None)
            return _stamp_deferred_until(grouped, _group_deferred(group))

        now = datetime.now(timezone.utc)
        with session.begin_nested() as savepoint:
            for index, row in assignment.items():
                if row is delivery:
                    continue
                values = {PublicationDelivery.payload_json:
                          _group_payload_deferred(row.payload_json,
                                                  groups[index])}
                if (row.attempts or 0) == 0:
                    anchor = _member_time(groups[index][0])
                    values[PublicationDelivery.next_attempt_at] = min(
                        anchor + timedelta(seconds=ANALYST_EDIT_GROUP_SECONDS),
                        now + timedelta(seconds=ANALYST_EDIT_GROUP_SECONDS))
                deferred = _group_deferred(groups[index])
                if deferred is not None:
                    due = values.get(PublicationDelivery.next_attempt_at,
                                     _utc(row.next_attempt_at))
                    if due is None or deferred > due:
                        values[PublicationDelivery.next_attempt_at] = deferred
                updated = session.query(PublicationDelivery).filter(
                    PublicationDelivery.id == row.id,
                    PublicationDelivery.status.in_(
                        (PublicationDeliveryStatus.PENDING.value,
                         PublicationDeliveryStatus.RETRY.value)),
                ).update(values, synchronize_session=False)
                if not updated:
                    savepoint.rollback()
                    return False
                session.expire(row)
            for row in spare_rows:
                earliest = min(
                    (member for _r, group in connected if _r is row
                     for member in group),
                    key=lambda member: _member_time(member))
                owner = next(index for index, group in enumerate(groups)
                             if earliest in group)
                updated = session.query(PublicationDelivery).filter(
                    PublicationDelivery.id == row.id,
                    PublicationDelivery.status.in_(
                        (PublicationDeliveryStatus.PENDING.value,
                         PublicationDeliveryStatus.RETRY.value)),
                ).update(
                    {PublicationDelivery.status:
                     PublicationDeliveryStatus.FAILED.value,
                     PublicationDelivery.last_error: SUPERSEDED,
                     PublicationDelivery.payload_json:
                     {**(row.payload_json or {}),
                      'superseded_by': group_row_id[owner]}},
                    synchronize_session=False)
                if not updated:
                    savepoint.rollback()
                    return False
                session.expire(row)
            delivery.payload_json = _group_payload_deferred(
                payload, groups[own_group])
            deferred = _group_deferred(groups[own_group])
            if deferred is not None and (
                    _utc(delivery.next_attempt_at) is None
                    or deferred > _utc(delivery.next_attempt_at)):
                delivery.next_attempt_at = deferred
            session.flush()
        return True

    def _supersede_unpublished(self, session, delivery):
        """A newer unpublished event replaces the older one (compound final
        target = one notice; accumulated card edits merge to the latest
        state; analyst edits inside the window merge before/after). The
        superseded row stays as record, never as an exhaustion alarm."""
        payload = delivery.payload_json or {}
        if _sequence_exempt(payload):
            return
        live = _is_live_channel_notice(delivery)
        card_edit = delivery.operation == 'UPDATE' and not _ordered_spot_payload(payload)
        scope = payload.get('supersede_scope')
        if not (live or card_edit or scope):
            return
        # Financial-event order decides supersede, never delivery row
        # id: a recovered intent's row is newer than every notice saved
        # since its event, and when two deposits both failed both
        # intents carry the same delivery-id watermark, so the first
        # recovered row must not look newer than the later event. Each
        # scoped notice is stamped with its financial event
        # (notice_event_seq); the watermark remains only as the
        # fallback for rows saved before that stamp existed.
        watermark = payload.get('notice_event_watermark')
        seq = payload.get('notice_event_seq')
        seq = seq if type(seq) is int else None
        # The scope itself names the audience row: judge by it even if
        # a legacy row was created before its linkage was stamped.
        effective_trade_id = delivery.user_trade_id
        effective_rec_id = delivery.recommendation_id
        if scope and str(scope).startswith('trade:') and effective_trade_id is None:
            try:
                effective_trade_id = int(str(scope).split(':', 1)[1])
            except (ValueError, IndexError) as exc:
                _log_swallowed(logger, 'publication_outbox:trade_scope_parse',
                               exc, level=logging.DEBUG)
        if scope and str(scope).startswith(('analyst:', 'analyst-edit:')) \
                and effective_rec_id is None:
            try:
                effective_rec_id = int(str(scope).rsplit(':', 1)[1])
            except (ValueError, IndexError) as exc:
                _log_swallowed(logger, 'publication_outbox:analyst_scope_parse',
                               exc, level=logging.DEBUG)
        if _is_edit_notice(payload):
            stamped = _stamp_edit_group(payload, delivery)
            if stamped is not payload:
                delivery.payload_json = stamped
                payload = stamped
            # One anchored grouping rule for the analyst's private
            # edits, whichever path each deposit took; the paths
            # below remain the fallback for channel edits, unknown
            # occurrence, and a newer lifecycle notice.
            if self._regroup_pending_edits(session, delivery, scope, seq,
                                           watermark):
                return
        if scope and (seq is not None or type(watermark) is int):
            newer_query = session.query(PublicationDelivery).filter(
                PublicationDelivery.id < delivery.id,
                PublicationDelivery.telegram_channel_id == delivery.telegram_channel_id,
                PublicationDelivery.operation == delivery.operation,
            )
            if effective_trade_id is not None:
                # The trade is the audience identity; its source
                # recommendation linkage must not hide its own notices.
                # A legacy row saved before the linkage stamp carries
                # the trade only in its payload scope with the column
                # still NULL: admit those rows here and let the scope
                # family check below judge them (another trade's scope
                # never matches).
                newer_query = newer_query.filter(or_(
                    PublicationDelivery.user_trade_id == effective_trade_id,
                    PublicationDelivery.user_trade_id.is_(None)))
            else:
                newer_query = newer_query.filter(
                    PublicationDelivery.user_trade_id.is_(None))
                if effective_rec_id is not None:
                    newer_query = newer_query.filter(
                        PublicationDelivery.recommendation_id == effective_rec_id)
            newer = [row for row in newer_query.all()
                     if not _sequence_exempt(row.payload_json)
                     and self._is_newer_notice_event(row, delivery, scope, seq, watermark)]
            if newer:
                # Analyst edits group, they do not stale each other:
                # when this older edit arrives after a newer edit of
                # the same scope was already saved still unpublished
                # and regrouping above could not run (unknown
                # occurrence, or the newer notice cannot be
                # rewritten), merge this edit's content into that
                # pending grouped notice before dropping this row —
                # dropping it bare sent a message carrying the newer
                # field only. A newer lifecycle notice keeps the
                # established rule (the edit is stale beside it), and
                # an attempted row whose send Telegram has not
                # confirmed rejected is never rewritten.
                # Grouping is judged by the anchored span: only a
                # surviving newer group whose whole span with this
                # edit stays inside 60 seconds can accept its
                # content. When no newer row can accept it — every
                # newer group spans outside the window with this
                # edit, or the one inside it is already gone (merged
                # into a grouped notice anchored outside the window
                # and dropped, already sent, or attempted without a
                # confirmed rejection) — this edit stays a separate
                # message. Edits group, they never stale each other:
                # dropping it bare here lost the first of three edits
                # at 0/40/80 seconds, whose second edit had merged
                # into the third and whose dropped row then blocked
                # separation while accepting no merge.
                mergeable = [row for row in newer
                             if _is_edit_notice(row.payload_json)
                             and row.status in (
                                 PublicationDeliveryStatus.PENDING.value,
                                 PublicationDeliveryStatus.RETRY.value)
                             and ((row.attempts or 0) == 0
                                  or (row.payload_json or {}).get(
                                      'retryable_confirmed'))
                             and _edits_within_group_window(
                                 payload, row.payload_json, delivery, row)]
                separate_edits = (
                    _is_edit_notice(payload)
                    and not mergeable
                    and all(_is_edit_notice(row.payload_json) for row in newer))
                if _is_edit_notice(payload) and mergeable and all(
                        _is_edit_notice(row.payload_json) for row in newer):
                    target = max(mergeable, key=lambda row: (
                        (row.payload_json or {}).get('notice_event_seq')
                        if type((row.payload_json or {}).get('notice_event_seq')) is int
                        else -1, row.id))
                    merged = self._merge_edit_payloads(
                        target.payload_json or {}, payload)
                    # A deferral covering either side (including a
                    # stamp-less deferred target judged by its own
                    # schedule) covers the merged notice.
                    deferred = max(
                        [stamp for stamp in (
                            _deferred_until(target.payload_json, target),
                            _deferred_until(payload, delivery))
                         if stamp is not None], default=None)
                    merged = _stamp_deferred_until(merged, deferred)
                    values = {PublicationDelivery.payload_json: merged}
                    if (target.attempts or 0) == 0:
                        # The merged group's anchor may be this older
                        # edit: due 60 seconds after the anchor, not
                        # after the target's own later edit. An
                        # attempted row keeps its Retry-After spacing.
                        anchor, _last = _edit_group_span(merged, target)
                        if anchor is not None:
                            now = datetime.now(timezone.utc)
                            values[PublicationDelivery.next_attempt_at] = min(
                                anchor + timedelta(
                                    seconds=ANALYST_EDIT_GROUP_SECONDS),
                                now + timedelta(
                                    seconds=ANALYST_EDIT_GROUP_SECONDS))
                    if deferred is not None:
                        due = values.get(
                            PublicationDelivery.next_attempt_at,
                            _utc(target.next_attempt_at))
                        if due is None or deferred > due:
                            values[PublicationDelivery.next_attempt_at] = \
                                deferred
                    # CAS like the older-row supersede below: if another
                    # worker has just claimed the grouped row, this edit
                    # stays pending and sends on its own rather than its
                    # content being merged into a row already in flight.
                    updated = session.query(PublicationDelivery).filter(
                        PublicationDelivery.id == target.id,
                        PublicationDelivery.status.in_(
                            (PublicationDeliveryStatus.PENDING.value,
                             PublicationDeliveryStatus.RETRY.value)),
                    ).update(values, synchronize_session=False)
                    if not updated:
                        return
                    delivery.status = PublicationDeliveryStatus.FAILED.value
                    delivery.last_error = SUPERSEDED
                    delivery.payload_json = {**payload,
                                             'superseded_by': target.id}
                    session.flush()
                    return
                if not separate_edits:
                    delivery.status = PublicationDeliveryStatus.FAILED.value
                    delivery.last_error = SUPERSEDED
                    delivery.payload_json = {**payload,
                                             'superseded_by': max(row.id for row in newer)}
                    session.flush()
                    return
                # Separate edits: fall through; this older edit still
                # supersedes/merges only rows older than itself below.
        if not scope and (live or card_edit):
            # Channel sequence, judged by occurrence: a notice saved
            # after a later event already stands (pending, in flight
            # or sent) is stale beside it, exactly as if it had been
            # saved first and that event had superseded it. Row-id
            # order inverted this — an earlier edit arriving after a
            # target notice dropped the target notice, and an
            # earlier lifecycle notice dropped the later one it
            # should have yielded to. Edit groups are the exception:
            # they group or keep their occurrence order, they never
            # stale each other.
            later_query = session.query(PublicationDelivery).filter(
                PublicationDelivery.id != delivery.id,
                PublicationDelivery.telegram_channel_id
                == delivery.telegram_channel_id,
                PublicationDelivery.recommendation_id
                == delivery.recommendation_id,
                PublicationDelivery.status.in_(
                    (PublicationDeliveryStatus.PENDING.value,
                     PublicationDeliveryStatus.RETRY.value,
                     PublicationDeliveryStatus.PROCESSING.value,
                     PublicationDeliveryStatus.SENT.value)),
            )
            later_query = later_query.filter(
                PublicationDelivery.operation.in_(
                    _CHANNEL_NOTICE_OPERATIONS)
                if live else
                PublicationDelivery.operation == 'UPDATE')
            later = [row for row in later_query.all()
                     if not _sequence_exempt(row.payload_json)
                     and not _ordered_spot_payload(row.payload_json)
                     and not (_is_edit_notice(payload)
                              and _is_edit_notice(row.payload_json))
                     and _precedes(delivery, row)]
            if later:
                delivery.status = PublicationDeliveryStatus.FAILED.value
                delivery.last_error = SUPERSEDED
                delivery.payload_json = {
                    **payload,
                    'superseded_by': max(later, key=_notice_order_key).id}
                session.flush()
                return
        query = session.query(PublicationDelivery).filter(
            PublicationDelivery.id < delivery.id,
            PublicationDelivery.telegram_channel_id == delivery.telegram_channel_id,
            PublicationDelivery.status.in_((PublicationDeliveryStatus.PENDING.value,
                                            PublicationDeliveryStatus.RETRY.value)),
        )
        if scope:
            query = query.filter(PublicationDelivery.operation == delivery.operation)
            if effective_trade_id is not None:
                # Legacy scope-only rows (column still NULL) are judged
                # by the scope family check in the loop below, exactly
                # as in the newer-row query above.
                query = query.filter(or_(
                    PublicationDelivery.user_trade_id == effective_trade_id,
                    PublicationDelivery.user_trade_id.is_(None)))
            elif str(scope).startswith(('analyst:', 'analyst-edit:')):
                query = query.filter(PublicationDelivery.user_trade_id.is_(None))
                if effective_rec_id is not None:
                    query = query.filter(PublicationDelivery.recommendation_id == effective_rec_id)
        elif live:
            query = query.filter(
                PublicationDelivery.recommendation_id == delivery.recommendation_id,
                PublicationDelivery.operation.in_(_CHANNEL_NOTICE_OPERATIONS))
        else:
            query = query.filter(
                PublicationDelivery.recommendation_id == delivery.recommendation_id,
                PublicationDelivery.operation == 'UPDATE')
        for older in query.all():
            older_payload = older.payload_json or {}
            # Attempted rows are superseded only when Telegram confirmed
            # the message was NOT sent (rejection / Retry-After): an
            # unconfirmed attempt may already be standing in the channel.
            if (older.attempts or 0) > 0 and not older_payload.get('retryable_confirmed'):
                continue
            if _sequence_exempt(older_payload):
                continue
            if scope and not self._is_older_notice_event(
                    older, delivery, scope, seq, watermark):
                continue
            if not scope and not _precedes(older, delivery) and not (
                    _is_edit_notice(payload)
                    and _is_edit_notice(older_payload)):
                # Saved before this row but occurred after it: not
                # this notice's to supersede (the stale check above
                # already yielded to it where it stands).
                continue
            if _is_edit_notice(payload) and _is_edit_notice(older_payload):
                if not _edits_within_group_window(
                        payload, older_payload, delivery, older):
                    # Occurred outside the grouping window (the older
                    # edit was still unpublished only because sending
                    # or recovery lagged): both messages stay separate.
                    continue
                # The merged content keeps any deferral covering the
                # older notice (judged by its schedule when it was
                # deferred before the stamp existed); the enqueue due
                # computation honours the stamp, so this fresh row
                # cannot send covered edits early.
                delivery.payload_json = _stamp_deferred_until(
                    self._merge_edit_payloads(
                        delivery.payload_json or {}, older_payload),
                    _deferred_until(older_payload, older))
            # CAS, never an ORM overwrite from a stale read: a row another
            # worker has just claimed (PROCESSING) or settled must not be
            # dropped by this supersede.
            session.query(PublicationDelivery).filter(
                PublicationDelivery.id == older.id,
                PublicationDelivery.status.in_((PublicationDeliveryStatus.PENDING.value,
                                                PublicationDeliveryStatus.RETRY.value)),
            ).update({PublicationDelivery.status: PublicationDeliveryStatus.FAILED.value,
                      PublicationDelivery.last_error: SUPERSEDED,
                      PublicationDelivery.payload_json: {**older_payload,
                                                         'superseded_by': delivery.id}},
                     synchronize_session=False)

    def enqueue_private_notice(self, session, *, recipient_chat_id, text, event_key,
                               recommendation_id=None, user_trade_id=None,
                               payload=None, wake_worker=True):
        """One durable private financial notice per destination/event in
        this same box: idempotency key, bounded retry, readable receipt."""
        body = {**(payload or {}), 'text': text}
        body.setdefault('priority', _notice_priority('FOLLOWER_NOTICE', body))
        if recommendation_id is not None:
            # The receipt/audience link is stamped at creation inside
            # enqueue_operation, before supersede runs, so a follower
            # notice is judged against its trade's saved notices.
            return self.enqueue_operation(
                session, recommendation_id, [recipient_chat_id], 'FOLLOWER_NOTICE',
                event_key, payload=body, wake_worker=wake_worker,
                user_trade_id=user_trade_id)[0]
        key = f"user-trade:{user_trade_id}:channel:{recipient_chat_id}:operation:FOLLOWER_NOTICE:event:{event_key}"
        delivery = session.query(PublicationDelivery).filter_by(idempotency_key=key).one_or_none()
        if delivery is None:
            if body.get('supersede_scope'):
                seq = self._derive_notice_event_seq(session, body, None, user_trade_id)
                if type(seq) is int:
                    body['notice_event_seq'] = seq
            delivery = PublicationDelivery(
                recommendation_id=None, user_trade_id=user_trade_id,
                telegram_channel_id=int(recipient_chat_id), operation='FOLLOWER_NOTICE',
                status=PublicationDeliveryStatus.PENDING.value,
                idempotency_key=key, payload_json=body,
                next_attempt_at=datetime.now(timezone.utc))
            session.add(delivery)
            session.flush()
            self._supersede_unpublished(session, delivery)
            # Content merged in from a deferred notice keeps its
            # deferral on this path too.
            deferred = _deferred_until(delivery.payload_json)
            if deferred is not None \
                    and deferred > _utc(delivery.next_attempt_at):
                delivery.next_attempt_at = deferred
            if wake_worker:
                _wake_on_outer_commit(session, self)
        return delivery

    @staticmethod
    def _admin_chat_id():
        import re as _re
        admin = str(settings.TELEGRAM_ADMIN_CHAT_ID or '').strip()
        return int(admin) if _re.fullmatch(r'[1-9][0-9]{0,15}', admin) else None

    def _enqueue_delivery_alarm(self, session, delivery, *, kind, reason_ar, recipients_override=None):
        """Exhaustion / unconfirmed-projection alarm to the analyst (or the
        private recipient) and the owner. Durable, deduplicated per
        delivery, Arabic, qualified reference, no internal identifier.
        Never alarms about an alarm."""
        if delivery.operation == DELIVERY_ALERT:
            return []
        if _is_ops_drill_payload(delivery.payload_json):
            return []  # a designed drill failure is alarmed, labelled, by the ops sweep only
        from capitalguard.infrastructure.db.models import User
        recipients = set(recipients_override or ())
        asset = side = None
        if recipients_override is None and delivery.telegram_channel_id and delivery.telegram_channel_id > 0:
            recipients.add(int(delivery.telegram_channel_id))
        if delivery.recommendation_id is not None:
            row = (session.query(User.telegram_user_id, Recommendation.asset, Recommendation.side)
                   .join(Recommendation, Recommendation.analyst_id == User.id)
                   .filter(Recommendation.id == delivery.recommendation_id).first())
            if row:
                if recipients_override is None and type(row[0]) is int and row[0] > 0:
                    recipients.add(row[0])
                asset, side = row[1], row[2]
        admin = self._admin_chat_id()
        if admin and recipients_override is None:
            recipients.add(admin)
        if not recipients:
            logger.error("PublicationOutbox alarm has no recipient delivery_id=%s kind=%s", delivery.id, kind)
            return []
        # Alarm text is sent with HTML parse mode: every stored/external
        # value (asset, side, channel title, reason) is escaped before it
        # enters the text, so a title carrying tags can neither break the
        # send nor inject markup.
        where = (f"{html.escape(str(asset))} {html.escape(str(side))}"
                 if asset and side else 'التوصية')
        # Name the destination and the detailed reason from the outbox
        # record itself; where the record carries neither, declare that
        # instead of a bare «وجهته». Internal ids/codes stay internal.
        destination = 'الوجهة غير مسجلة في سجل التسليم'
        dest_id = delivery.telegram_channel_id
        try:
            if isinstance(dest_id, int) and dest_id < 0:
                from capitalguard.infrastructure.db.models import Channel
                title = (session.query(Channel.title)
                         .filter(Channel.telegram_channel_id == dest_id).first())
                if title and title[0]:
                    destination = f'قناة «{html.escape(str(title[0]))}»'
            elif isinstance(dest_id, int) and dest_id > 0:
                known = (session.query(User.id)
                         .filter(User.telegram_user_id == dest_id).first())
                if known:
                    destination = 'محادثة خاصة مع مستلم مسجل'
        except Exception:
            logger.warning("PublicationOutbox alarm destination lookup failed delivery_id=%s",
                           delivery.id)
        operation_ar = {
            'CREATE': 'نشر البطاقة', 'UPDATE': 'تحديث البطاقة',
            'REPLY': 'إشعار حدث', 'CLOSE': 'إشعار إغلاق',
            'FOLLOWER_NOTICE': 'إشعار متابع', 'REPLACE': 'البطاقة البديلة',
        }.get(delivery.operation, 'إشعار')
        attempts = delivery.attempts if type(delivery.attempts) is int else None
        attempts_text = f' بعد {attempts} محاولات مسجلة' if attempts else ''
        reason = html.escape(_alarm_reason_ar(delivery, kind, reason_ar))
        if kind == 'containment':
            text = (f"⚠️ احتواء معلن: نُشرت بطاقة بديلة صحيحة لتوصية {where}، "
                    f"وتعذّر تحييد البطاقة الأصلية العالقة فبقيت ظاهرة ومعلنة هنا. "
                    f"الوجهة: {destination}. العملية: {operation_ar}{attempts_text}. "
                    f"السبب: {reason}. الخطوة: احذف الأصلية يدوياً من القناة؛ البديلة والسجل هما الحاضر.")
        elif kind == 'unconfirmed':
            text = (f"⚠️ إسقاط غير مثبت: لم يتأكد وصول {operation_ar} {where} إلى وجهته، "
                    f"ولم يُعاد نشره حتى لا يتكرر. البطاقة والسجل محدّثان، والإشعار وحده غير مثبت. "
                    f"الوجهة: {destination}{attempts_text}. "
                    f"السبب: {reason}. الخطوة: راجع سجل التوصية وحالة التسليم.")
        else:
            text = (f"⚠️ استُنفدت محاولات تسليم {operation_ar} {where} ولم يصل إلى وجهته. "
                    f"الوجهة: {destination}{attempts_text}. "
                    f"السبب: {reason}. البطاقة والسجل محدّثان. "
                    f"الخطوة: راجع حالة التسليم في السجل ثم أعد الإرسال من مسار الحالة.")
        alarms = []
        for chat_id in sorted(recipients):
            key = f"delivery-alarm:{delivery.id}:{kind}"
            existing = session.query(PublicationDelivery).filter_by(
                idempotency_key=self._key(delivery.recommendation_id or 0, chat_id, DELIVERY_ALERT, key)
                if delivery.recommendation_id is not None else
                f"user-trade:{delivery.user_trade_id}:channel:{chat_id}:operation:{DELIVERY_ALERT}:event:{key}"
            ).one_or_none()
            if existing is not None:
                alarms.append(existing)
                continue
            alarm = PublicationDelivery(
                recommendation_id=delivery.recommendation_id,
                user_trade_id=delivery.user_trade_id,
                telegram_channel_id=chat_id, operation=DELIVERY_ALERT,
                status=PublicationDeliveryStatus.PENDING.value,
                idempotency_key=(self._key(delivery.recommendation_id, chat_id, DELIVERY_ALERT, key)
                                 if delivery.recommendation_id is not None else
                                 f"user-trade:{delivery.user_trade_id}:channel:{chat_id}:operation:{DELIVERY_ALERT}:event:{key}"),
                payload_json={'text': text, 'priority': 0, 'alarm_kind': kind,
                              'alarm_for_delivery_id': delivery.id},
                next_attempt_at=datetime.now(timezone.utc))
            session.add(alarm)
            alarms.append(alarm)
        session.flush()
        _wake_on_outer_commit(session, self)
        return alarms

    def _enqueue_publish_receipt(self, session, delivery, channel_id, message_id, face_identity):
        try:
            from capitalguard.infrastructure.db.models import Channel, User
            from capitalguard.interfaces.telegram.private_face import post_link, publication_receipt
            row = (session.query(User.telegram_user_id, Recommendation.asset,
                                 Recommendation.side, Recommendation.status,
                                 Recommendation.order_type, Recommendation.entry)
                   .join(Recommendation, Recommendation.analyst_id == User.id)
                   .filter(Recommendation.id == delivery.recommendation_id).first())
            if not row or type(row[0]) is not int or row[0] <= 0:
                return
            channel = session.query(Channel.title, Channel.username).filter(
                Channel.telegram_channel_id == channel_id).first()
            title = (channel[0] if channel else None) or face_identity.get('channel_name')
            username = channel[1] if channel else None
            status = getattr(row[3], 'value', row[3])
            order_type = getattr(row[4], 'value', row[4])
            _delta = None
            if str(order_type).upper() == 'MARKET' and row[5] is not None:
                try:
                    from capitalguard.infrastructure.db.models import RecommendationEvent
                    _ev = (session.query(RecommendationEvent.event_data)
                           .filter(RecommendationEvent.recommendation_id == delivery.recommendation_id,
                                   RecommendationEvent.event_type == 'CREATED_ACTIVE')
                           .order_by(RecommendationEvent.id.desc()).first())
                    _reviewed = (_ev[0] or {}).get('reviewed_venue_price') if _ev else None
                    if _reviewed:
                        from decimal import Decimal
                        _delta = float((Decimal(str(row[5])) - Decimal(str(_reviewed)))
                                       / Decimal(str(_reviewed)) * 100)
                except Exception:
                    _delta = None
            text = publication_receipt(
                asset=row[1], side=getattr(row[2], 'value', row[2]),
                channel_title=title, delivered=True,
                link=post_link(username, channel_id, message_id),
                market_delta_pct=_delta,
                market_entry=(format(row[5], 'f') if str(order_type).upper() == 'MARKET'
                              and row[5] is not None else None),
                status_label={'ACTIVE': 'مفعّلة', 'PENDING': 'بانتظار الدخول'}.get(str(status), 'محفوظة'))
            self.enqueue_private_notice(
                session, recipient_chat_id=row[0], text=text,
                event_key=f'publish-receipt:{delivery.id}',
                recommendation_id=delivery.recommendation_id,
                payload={'notice_kind': 'publish_receipt'})
        except Exception as exc:
            # A receipt failure never undoes a confirmed publication; the
            # exhaustion alarm path covers a lost private notice.
            logger.error('publish receipt enqueue failed delivery_id=%s error=%s',
                         delivery.id, _safe_error_code(exc))

    async def _delete_previous_live(self, delivery_id):
        """After a confirmed new live event (or a stuck publish past two
        minutes), delete the predecessor if still inside 48 hours. Any
        failure or age keeps it naturally: no neutral edit, no alarm, no
        blocking. Outcome is recorded on the delivery row.

        The predecessor is resolved at delete time, not only at enqueue
        time: a notice inserted while its predecessor was still in flight
        (claimed, message id unrecorded) must delete that predecessor once
        it lands, not the older post both rows happened to name. While an
        earlier live notice is still in flight the outcome is deferred
        (no outcome recorded) so maintenance retries after it resolves."""
        with session_scope() as session:
            delivery = session.query(PublicationDelivery).filter_by(id=delivery_id).first()
            if delivery is None or _is_plan_channel_notice(delivery):
                # Ordered plan steps publish every step and keep each
                # one standing; a legacy previous-live link on such a
                # row never deletes its predecessor.
                return
            payload = dict(delivery.payload_json or {})
            if payload.get('previous_live_outcome'):
                return
            # A predecessor still in flight defers the outcome,
            # judged by occurrence: the earlier group may sit on a
            # larger row than this notice, and a successor in flight
            # is not this notice's predecessor.
            earlier = session.query(PublicationDelivery).filter(
                PublicationDelivery.recommendation_id == delivery.recommendation_id,
                PublicationDelivery.telegram_channel_id == delivery.telegram_channel_id,
                PublicationDelivery.operation.in_(_CHANNEL_NOTICE_OPERATIONS),
                PublicationDelivery.id != delivery.id,
                PublicationDelivery.status == PublicationDeliveryStatus.PROCESSING.value,
                func.coalesce(PublicationDelivery.attempts, 0) > 0,
            ).all()
            in_flight = [row for row in earlier
                         if not _ordered_spot_payload(row.payload_json)
                         and not _plan_notice_payload(row.payload_json)
                         and _precedes(row, delivery)]
            if in_flight:
                delivery.payload_json = {
                    **payload,
                    'previous_live_pending_delivery_id':
                        max(in_flight, key=_notice_order_key).id}
                session.commit()
                return
            latest = self._latest_sent_live_notice(
                session, delivery.recommendation_id, delivery.telegram_channel_id,
                before_row=delivery)
            recorded_id = payload.get('previous_live_delivery_id')
            recorded_message = payload.get('previous_live_message_id')
            recorded_row = (session.query(PublicationDelivery)
                            .filter_by(id=recorded_id).first()
                            if _valid_post_id(recorded_id) else None)
            latest_row = (session.query(PublicationDelivery)
                          .filter_by(id=latest[0]).first()
                          if latest is not None else None)
            # The resolved predecessor wins when it occurred after
            # the recorded one (or the recorded link names no usable
            # post); occurrence decides, never which row id is
            # larger. A recorded post with no row left keeps the
            # established fallback.
            if latest is not None and (
                    not _valid_post_id(recorded_message)
                    or (recorded_row is not None
                        and not _precedes(recorded_row, delivery))
                    or (recorded_row is not None and latest_row is not None
                        and not _precedes(latest_row, recorded_row))):
                payload['previous_live_delivery_id'] = latest[0]
                payload['previous_live_message_id'] = latest[1]
                payload['previous_live_sent_at'] = latest[2]
            elif _valid_post_id(recorded_message) and (
                    recorded_row is None
                    or _precedes(recorded_row, delivery)):
                pass  # recorded predecessor is newer than any SENT row seen
            else:
                return
            payload.pop('previous_live_pending_delivery_id', None)
            delivery.payload_json = payload
            session.commit()
            message_id = payload['previous_live_message_id']
            sent_at = payload.get('previous_live_sent_at')
            channel_id = delivery.telegram_channel_id
        outcome = 'kept'
        try:
            sent = datetime.fromisoformat(sent_at) if isinstance(sent_at, str) else None
        except ValueError:
            sent = None
        if sent is not None and sent.tzinfo is None:
            sent = sent.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - sent).total_seconds() if sent else None
        if age is not None and age >= PREVIOUS_DELETE_WINDOW_SECONDS:
            outcome = 'kept_over_48h'
        else:
            delete = getattr(self.notifier, 'delete_channel_message', None)
            if callable(delete):
                try:
                    result = delete(channel_id, message_id)
                    if inspect.isawaitable(result):
                        result = await result
                    outcome = 'deleted' if result is True else 'kept_delete_refused'
                except Exception as exc:
                    logger.warning("Previous live delete failed delivery_id=%s error=%s",
                                   delivery_id, _safe_error_code(exc))
                    outcome = 'kept_delete_failed'
            else:
                outcome = 'kept_no_delete_route'
        with session_scope() as session:
            delivery = session.query(PublicationDelivery).filter_by(id=delivery_id).first()
            if delivery is not None and not (delivery.payload_json or {}).get('previous_live_outcome'):
                delivery.payload_json = {**(delivery.payload_json or {}),
                                         'previous_live_outcome': outcome}
                session.commit()

    async def _neutralize_replaced_original(self, delivery_id):
        """Replacement card is live: delete the original if possible. If
        neutralization is impossible the result is declared containment
        (alarm to analyst+owner, original declared stuck), never a clean
        close. A deleted-card repair has no original left to neutralize."""
        with session_scope() as session:
            delivery = session.query(PublicationDelivery).filter_by(id=delivery_id).first()
            if delivery is None:
                return
            payload = dict(delivery.payload_json or {})
            if payload.get('original_neutralization'):
                return
            original_id = payload.get('replace_message_id')
            channel_id = delivery.telegram_channel_id
            new_id = delivery.telegram_message_id
            if not _valid_post_id(original_id) or original_id == new_id:
                # The replacement may have been enqueued/sent while the
                # original CREATE was still in flight, so no original was
                # recorded then. Resolve it now from the SENT card rows:
                # a different standing card is the original to neutralize.
                standing = session.query(PublicationDelivery.telegram_message_id).filter(
                    PublicationDelivery.recommendation_id == delivery.recommendation_id,
                    PublicationDelivery.telegram_channel_id == channel_id,
                    PublicationDelivery.operation.in_(
                        (PublicationDeliveryOperation.CREATE.value, REPLACE)),
                    PublicationDelivery.status == PublicationDeliveryStatus.SENT.value,
                    PublicationDelivery.id != delivery.id,
                ).order_by(PublicationDelivery.id.desc()).limit(5).all()
                original_id = next((mid for (mid,) in standing
                                    if _valid_post_id(mid) and mid != new_id), None)
                if original_id is not None:
                    delivery.payload_json = {**payload, 'replace_message_id': original_id}
                    session.commit()
        if not _valid_post_id(original_id) or original_id == new_id:
            outcome = 'no_original'
        else:
            delete = getattr(self.notifier, 'delete_channel_message', None)
            outcome = 'containment_declared'
            if callable(delete):
                try:
                    result = delete(channel_id, original_id)
                    if inspect.isawaitable(result):
                        result = await result
                    if result is True:
                        outcome = 'deleted'
                except Exception as exc:
                    logger.warning("Replaced original delete failed delivery_id=%s error=%s",
                                   delivery_id, _safe_error_code(exc))
        with session_scope() as session:
            delivery = session.query(PublicationDelivery).filter_by(id=delivery_id).one()
            delivery.payload_json = {**(delivery.payload_json or {}),
                                     'original_neutralization': outcome}
            if outcome == 'containment_declared':
                self._enqueue_delivery_alarm(
                    session, delivery, kind='containment',
                    reason_ar='تعذّر حذف البطاقة الأصلية بعد نشر البديلة')
            session.commit()

    def _enqueue_replacement(self, session, source_delivery, *, reason, announce=False):
        """One replacement card for a stuck edit / deleted original, bound
        to the same logical card identity; deduplicated per source row."""
        if _is_ops_drill_payload(source_delivery.payload_json):
            return None  # never derive a real delivery from a drill row
        existing = session.query(PublicationDelivery).filter_by(
            idempotency_key=self._key(source_delivery.recommendation_id,
                                      source_delivery.telegram_channel_id,
                                      REPLACE, f"replace:{source_delivery.id}")).one_or_none()
        if existing is not None:
            return existing
        published = session.query(PublishedMessage).filter_by(
            recommendation_id=source_delivery.recommendation_id,
            telegram_channel_id=source_delivery.telegram_channel_id).one_or_none()
        replacement = PublicationDelivery(
            recommendation_id=source_delivery.recommendation_id,
            telegram_channel_id=source_delivery.telegram_channel_id,
            operation=REPLACE, status=PublicationDeliveryStatus.PENDING.value,
            idempotency_key=self._key(source_delivery.recommendation_id,
                                      source_delivery.telegram_channel_id,
                                      REPLACE, f"replace:{source_delivery.id}"),
            payload_json={'priority': 1, 'replace_reason': reason,
                          'replace_message_id': published.telegram_message_id if published else None,
                          'announce_repost': bool(announce)},
            next_attempt_at=datetime.now(timezone.utc))
        session.add(replacement)
        session.flush()
        _wake_on_outer_commit(session, self)
        return replacement

    async def publish_for_recommendation(
        self,
        session: Session,
        recommendation_entity: Any,
        channel_ids: Iterable[int],
    ) -> Dict[str, List[Dict[str, Any]]]:
        deliveries = self.enqueue_create_deliveries(session, recommendation_entity.id, channel_ids, wake_worker=False)
        session.commit()
        report: Dict[str, List[Dict[str, Any]]] = {"success": [], "failed": [], "skipped": []}
        for delivery in deliveries:
            if delivery.status == PublicationDeliveryStatus.SENT.value:
                report["skipped"].append({"channel_id": delivery.telegram_channel_id, "reason": "Already sent"})
                continue
            result = await self._deliver_one(
                delivery.id, recommendation_entity, allow_failed_retry=True
            )
            report.setdefault(result["bucket"], []).append(result["item"])
        return report

    async def _notify_analyst_card_build_failed(
        self, recommendation_id: int, channel_id: int, operation: str, text: Optional[str] = None,
        *, reason_ar: Optional[str] = None,
    ) -> None:
        """Best effort private notice to the analyst (Recommendation.analyst_id -> User.telegram_user_id).
        A notice failure is logged and never changes the FAILED delivery record. `reason_ar` replaces the
        default card-build reason (F-44: shadow recommendation that never activated).  The visible text is
        Arabic with a qualified reference or «المرجع غير متاح»; internal ids and the raw operation stay in
        transport/logs only."""
        try:
            from capitalguard.infrastructure.db.models import User

            with session_scope() as session:
                row = (
                    session.query(User.telegram_user_id, User.analyst_code,
                                  Recommendation.public_ref, Recommendation.analyst_sequence)
                    .join(Recommendation, Recommendation.analyst_id == User.id)
                    .filter(Recommendation.id == recommendation_id)
                    .first()
                )
            chat_id = row[0] if row else None
            if chat_id is None:
                logger.error("PublicationOutbox card build failure: no analyst chat recommendation_id=%s", recommendation_id)
                return
            if text is None:
                from capitalguard.infrastructure.db.models import Channel
                from capitalguard.interfaces.telegram.private_face import publication_receipt
                with session_scope() as session:
                    channel = session.query(Channel.title).filter(
                        Channel.telegram_channel_id == channel_id).first()
                    rec_row = session.query(Recommendation.asset, Recommendation.side).filter(
                        Recommendation.id == recommendation_id).first()
                operation_ar = {'CREATE': 'النشر', 'UPDATE': 'تحديث البطاقة'}.get(operation, 'التسليم')
                reason = reason_ar or f'تعذّر بناء بطاقة التوصية فلم يكتمل {operation_ar}'
                _scoped = scoped_display_ref(row[1], 'R', row[3]) if row else None
                text = publication_receipt(
                    asset=rec_row[0] if rec_row else 'التوصية',
                    side=getattr(rec_row[1], 'value', rec_row[1]) if rec_row else '',
                    channel_title=channel[0] if channel else None,
                    delivered=False, reason=reason,
                    qualified_ref=display_ref_or_unavailable(_scoped, row[2] if row else None))
            fn = self.notifier.send_private_text
            if inspect.iscoroutinefunction(fn):
                await fn(chat_id, text)
            else:
                await asyncio.get_running_loop().run_in_executor(None, fn, chat_id, text)
        except Exception as notify_exc:
            logger.error(
                "PublicationOutbox analyst notice failed recommendation_id=%s error=%s",
                recommendation_id, _safe_error_code(notify_exc),
            )

    @staticmethod
    def _fail_before_send(delivery: PublicationDelivery, reason: str) -> None:
        """Keep terminal pre-send suppression with the existing outbox writer."""
        delivery.status = PublicationDeliveryStatus.FAILED.value
        delivery.last_error = reason

    @staticmethod
    def _fail_before_send_cas(session, delivery_id: int, reason: str) -> bool:
        """Terminal pre-send suppression as a compare-and-set: a stale read
        must never overwrite a row another worker has just claimed
        (PROCESSING) or already settled (SENT). Returns True when this
        call recorded the failure."""
        return bool(session.query(PublicationDelivery).filter(
            PublicationDelivery.id == delivery_id,
            PublicationDelivery.status.in_((PublicationDeliveryStatus.PENDING.value,
                                            PublicationDeliveryStatus.RETRY.value,
                                            PublicationDeliveryStatus.FAILED.value)),
        ).update({PublicationDelivery.status: PublicationDeliveryStatus.FAILED.value,
                  PublicationDelivery.last_error: reason},
                 synchronize_session=False))

    async def _deliver_one(
        self,
        delivery_id: int,
        recommendation_entity: Any,
        allow_failed_retry: bool = False,
    ) -> Dict[str, Any]:
        # One projection sequence per recommendation/channel covers the
        # direct path and the outbox scanner alike: they can never
        # interleave card edit / event publish / previous delete.
        key = None
        try:
            with session_scope() as session:
                row = session.query(PublicationDelivery.recommendation_id,
                                    PublicationDelivery.telegram_channel_id).filter_by(id=delivery_id).first()
            if row is not None and row[0] is not None and type(row[1]) is int and row[1] < 0:
                key = (row[0], row[1])
        except Exception:
            key = None
        if key is None:
            return await self._deliver_one_locked(delivery_id, recommendation_entity, allow_failed_retry)
        # An asyncio.Lock is bound to the loop that first contends it; a
        # lock shared across worker threads/loops can strand waiters on a
        # foreign loop forever. Scope the in-process sequence lock to
        # this loop: cross-thread exclusion is the DB claim CAS and the
        # earlier-PROCESSING check, which already refuse a second send.
        lock_key = (key, id(asyncio.get_running_loop()))
        lock = self._channel_locks.setdefault(lock_key, asyncio.Lock())
        async with lock:
            return await self._deliver_one_locked(delivery_id, recommendation_entity, allow_failed_retry)

    async def _deliver_one_locked(
        self,
        delivery_id: int,
        recommendation_entity: Any,
        allow_failed_retry: bool = False,
    ) -> Dict[str, Any]:
        # allow_failed_retry preserves the pre-B5 behavior of the explicit publish path
        # (publish_for_recommendation re-attempts a FAILED row). The background sweep never
        # selects FAILED rows and never passes this flag.
        with session_scope() as session:
            delivery = session.query(PublicationDelivery).filter_by(id=delivery_id).first()
            if not delivery:
                return {"bucket": "failed", "item": {"delivery_id": delivery_id, "error": "Delivery not found"}}
            if delivery.status == PublicationDeliveryStatus.SENT.value:
                # A recovered acceptance may still owe its containment /
                # predecessor delete: finish it once, never re-send.
                sent_payload = delivery.payload_json or {}
                finish = ('replace' if delivery.operation == REPLACE
                          and not sent_payload.get('original_neutralization')
                          else 'previous' if _is_live_channel_notice(delivery)
                          and not sent_payload.get('previous_live_outcome')
                          and (sent_payload.get('previous_live_delivery_id')
                               or sent_payload.get('previous_live_pending_delivery_id'))
                          else None)
                channel_id_sent = delivery.telegram_channel_id
                OUTBOX_DELIVERIES_TOTAL.labels(operation=delivery.operation, status="SKIPPED").inc()
                if finish == 'replace':
                    await self._neutralize_replaced_original(delivery_id)
                elif finish == 'previous':
                    await self._delete_previous_live(delivery_id)
                return {"bucket": "skipped", "item": {"channel_id": channel_id_sent, "reason": "Already sent"}}
            if _is_ops_drill_payload(delivery.payload_json):
                return {"bucket": "skipped",
                        "item": {"channel_id": delivery.telegram_channel_id,
                                 "reason": "Ops drill row is never delivered"}}
            if delivery.status in (PublicationDeliveryStatus.PENDING.value,
                                   PublicationDeliveryStatus.RETRY.value):
                # Literal schedule on every path: the direct publish path
                # and the scanner alike make zero Telegram contacts before
                # next_attempt_at (Retry-After, grouping, backoff).
                due_at = _utc(delivery.next_attempt_at)
                if due_at is not None and due_at > datetime.now(timezone.utc):
                    return {"bucket": "skipped",
                            "item": {"channel_id": delivery.telegram_channel_id,
                                     "reason": "Not due yet", "next_attempt_at": due_at.isoformat()}}
            if (delivery.status == PublicationDeliveryStatus.FAILED.value
                    and delivery.last_error in UNCONFIRMED_CODES):
                # Telegram may already hold this message; an explicit
                # re-publish must not create a second card/notice.
                return {"bucket": "failed",
                        "item": {"channel_id": delivery.telegram_channel_id,
                                 "error": delivery.last_error}}
            cohort = session.query(Recommendation.native_acceptance_revision, Recommendation.native_order_kind, Recommendation.entry_plan_terms).filter(
                Recommendation.id == delivery.recommendation_id
            ).one_or_none()
            plan_text = None
            if cohort is not None and cohort[1] == 'PLAN':
                if reviewed_plan_terms(cohort[1], cohort[0], cohort[2]) is not None:
                    if delivery.operation in (PublicationDeliveryOperation.CREATE.value, PublicationDeliveryOperation.UPDATE.value, REPLACE, DELIVERY_ALERT, *_PRIVATE_POST_ALERTS):
                        plan_text = ''  # Card operations and private edit evidence do not send lifecycle replies.
                    elif delivery.operation in (PublicationDeliveryOperation.REPLY.value,
                                                PublicationDeliveryOperation.FOLLOWER_NOTICE.value):
                        prefix = self._key(delivery.recommendation_id, delivery.telegram_channel_id,
                                           _LIVE_NOTICE_KEY, 'plan-event:')
                        plan_event_id = (delivery.payload_json or {}).get('plan_event_id')
                        if delivery.idempotency_key.startswith(prefix):
                            plan_text = self._plan_notice_text(session, delivery.recommendation_id, cohort[0],
                                delivery.payload_json, 'plan-event:' + delivery.idempotency_key[len(prefix):])
                        elif _valid_post_id(plan_event_id):
                            plan_text = self._plan_notice_text(
                                session, delivery.recommendation_id, cohort[0],
                                delivery.payload_json, f'plan-event:{plan_event_id}')
                        else:
                            expired_prefix = self._key(delivery.recommendation_id,
                                                       delivery.telegram_channel_id,
                                                       _LIVE_NOTICE_KEY, 'expired:')
                            if delivery.idempotency_key == expired_prefix + str(delivery.recommendation_id):
                                plan_text = self._plan_notice_text(
                                    session, delivery.recommendation_id, cohort[0],
                                    delivery.payload_json, f'expired:{delivery.recommendation_id}')
                        if plan_text and delivery.operation == PublicationDeliveryOperation.REPLY.value:
                            earlier = session.query(PublicationDelivery.id).filter(
                                PublicationDelivery.recommendation_id == delivery.recommendation_id,
                                PublicationDelivery.telegram_channel_id == delivery.telegram_channel_id,
                                PublicationDelivery.id < delivery.id,
                                PublicationDelivery.idempotency_key.like(prefix + '%'),
                                PublicationDelivery.status.in_((PublicationDeliveryStatus.PENDING.value,
                                    PublicationDeliveryStatus.RETRY.value, PublicationDeliveryStatus.PROCESSING.value)),
                            ).first()
                            if earlier is not None:
                                return {'bucket': 'skipped', 'item': {'delivery_id': delivery_id,
                                        'reason': 'Earlier PLAN notice still pending'}}
                if plan_text is None:
                    self._fail_before_send_cas(session, delivery_id,
                                               'STRUCTURED_PLAN_NEEDS_A_PLAN_AWARE_CARD')
                    session.commit()
                    return {"bucket": "skipped", "item": {"channel_id": delivery.telegram_channel_id,
                            "reason": "Structured entry needs a plan-aware card or a bound event"}}
            if cohort is not None and is_native_spot_paper_revision(cohort[0]):
                self._fail_before_send_cas(session, delivery_id, 'NATIVE_SPOT_PAPER_ONLY')
                session.commit()
                return {"bucket": "skipped", "item": {"channel_id": delivery.telegram_channel_id,
                        "reason": "Native Spot paper recommendations cannot be published"}}
            # E-M1: never deliver a recommendation that is still a shadow (not activated). Wait for activation
            # without consuming an attempt; if it never activates, fail visibly.
            if delivery.status in (
                PublicationDeliveryStatus.PENDING.value, PublicationDeliveryStatus.RETRY.value
            ):
                is_shadow = session.query(Recommendation.is_shadow).filter(
                    Recommendation.id == delivery.recommendation_id
                ).scalar()
                if is_shadow:
                    age = (datetime.now(timezone.utc) - (_utc(delivery.created_at) or datetime.now(timezone.utc))).total_seconds()
                    notify_shadow = None
                    if age > self.shadow_grace_seconds:
                        # F-44: tell the analyst once per recommendation (several channels fail together).
                        already_told = session.query(PublicationDelivery.id).filter(
                            PublicationDelivery.recommendation_id == delivery.recommendation_id,
                            PublicationDelivery.id != delivery.id,
                            PublicationDelivery.last_error == "SHADOW_NOT_ACTIVATED",
                        ).first() is not None
                        if self._fail_before_send_cas(session, delivery_id, "SHADOW_NOT_ACTIVATED"):
                            OUTBOX_DELIVERIES_TOTAL.labels(operation=delivery.operation, status="FAILED").inc()
                            if not already_told:
                                notify_shadow = (delivery.recommendation_id, delivery.telegram_channel_id, delivery.operation)
                    else:
                        # CAS deferral: never move the schedule of a row
                        # another worker has just claimed.
                        session.query(PublicationDelivery).filter(
                            PublicationDelivery.id == delivery_id,
                            PublicationDelivery.status.in_(
                                (PublicationDeliveryStatus.PENDING.value,
                                 PublicationDeliveryStatus.RETRY.value)),
                        ).update({PublicationDelivery.next_attempt_at:
                                  datetime.now(timezone.utc) + timedelta(seconds=10)},
                                 synchronize_session=False)
                    session.commit()
                    if notify_shadow:
                        await self._notify_analyst_card_build_failed(
                            *notify_shadow,
                            reason_ar=(
                                "لم يكتمل تفعيل التوصية لأن خطوة داخلية توقفت، "
                                "وهي غير مراقَبة أيضاً؛ أنشئها من جديد"
                            ),
                        )
                    return {"bucket": "skipped", "item": {"channel_id": delivery.telegram_channel_id, "reason": "Recommendation not activated"}}
            ordered_notice = _is_ordered_spot_notice(delivery)
            plan_notice = _is_plan_channel_notice(delivery)
            live_notice = _is_live_channel_notice(delivery)
            # Pinned to the standing card and single-send, like a live
            # notice; only predecessor deletion/supersede differ.
            pinned_notice = live_notice or plan_notice
            private_alert_code = _PRIVATE_POST_ALERTS.get(delivery.operation)
            single_send = ordered_notice or pinned_notice or bool(private_alert_code)
            if (delivery.operation != PublicationDeliveryOperation.UPDATE.value
                    and (delivery.attempts or 0) > 0 and not (
                    (delivery.payload_json or {}).get('retryable_confirmed')) and delivery.status in (
                    PublicationDeliveryStatus.PENDING.value, PublicationDeliveryStatus.RETRY.value)):
                # A row left retryable by an older worker may already have reached Telegram
                # (CREATE/REPLACE card, live/private notice alike). Seal it without a
                # network call; CAS avoids overriding a concurrent terminal record.
                # Card UPDATE is the one idempotent operation and may retry.
                terminal_code = _unconfirmed_code(delivery)
                sealed = session.query(PublicationDelivery).filter(
                    PublicationDelivery.id == delivery_id,
                    PublicationDelivery.status.in_((PublicationDeliveryStatus.PENDING.value,
                                                    PublicationDeliveryStatus.RETRY.value)),
                    PublicationDelivery.attempts > 0,
                ).update({PublicationDelivery.status: PublicationDeliveryStatus.FAILED.value,
                          PublicationDelivery.last_error: terminal_code}, synchronize_session=False)
                if sealed:
                    session.expire_all()
                    sealed_row = session.query(PublicationDelivery).filter_by(id=delivery_id).one()
                    self._enqueue_delivery_alarm(
                        session, sealed_row, kind='unconfirmed',
                        reason_ar='')  # reason derived from the row's last_error
                session.commit()
                if sealed:
                    OUTBOX_DELIVERIES_TOTAL.labels(operation=delivery.operation, status="FAILED").inc()
                    logger.warning("PublicationOutbox delivery_id=%s error=%s", delivery_id, terminal_code)
                return {"bucket": "failed" if sealed else "skipped",
                        "item": {"delivery_id": delivery_id, "error": terminal_code}}
            if live_notice and not _sequence_exempt(delivery.payload_json):
                # One live event sequence per recommendation/channel: a newer
                # event never overtakes an earlier one still in flight, and
                # an earlier confirmed-not-sent event is superseded here if
                # enqueue-time supersede could not see it yet.
                earlier_rows = session.query(PublicationDelivery).filter(
                    PublicationDelivery.recommendation_id == delivery.recommendation_id,
                    PublicationDelivery.telegram_channel_id == delivery.telegram_channel_id,
                    PublicationDelivery.operation.in_(_CHANNEL_NOTICE_OPERATIONS),
                    PublicationDelivery.id != delivery_id,
                    PublicationDelivery.status.in_(
                        (PublicationDeliveryStatus.PENDING.value,
                         PublicationDeliveryStatus.RETRY.value,
                         PublicationDeliveryStatus.PROCESSING.value)),
                ).order_by(PublicationDelivery.id).all()
                changed = False
                for earlier in earlier_rows:
                    earlier_payload = earlier.payload_json or {}
                    if _ordered_spot_payload(earlier_payload) or _sequence_exempt(earlier_payload):
                        continue
                    if earlier.status == PublicationDeliveryStatus.PROCESSING.value:
                        # One live sequence at a time, whichever row
                        # the in-flight notice sits on and whichever
                        # event occurred first: concurrent sends
                        # could land in either order.
                        if changed:
                            session.commit()
                        return {"bucket": "skipped",
                                "item": {"channel_id": delivery.telegram_channel_id,
                                         "reason": "Earlier live notice in flight"}}
                    if not _precedes(earlier, delivery):
                        # Occurrence, not row id, decides who is
                        # earlier: a recovered (0,40) group on a
                        # larger row still precedes (80), and (80)
                        # on a smaller row never precedes it; a
                        # later event is never dropped by an
                        # earlier one saved after it.
                        continue
                    if _is_edit_notice(earlier_payload) \
                            and _is_edit_notice(delivery.payload_json):
                        # Analyst edits group, they never supersede
                        # each other: an earlier edit group still
                        # unpublished — deferred by a 429 past this
                        # group's due time, or unmergeable when this
                        # group was enqueued — is an independent
                        # notice, not a stale one. This group waits
                        # for it instead of dropping it bare or
                        # overtaking it; a lifecycle notice keeps the
                        # established supersede below.
                        if changed:
                            session.commit()
                        return {"bucket": "skipped",
                                "item": {"channel_id": delivery.telegram_channel_id,
                                         "reason": "Earlier analyst edit group still pending"}}
                    if (earlier.attempts or 0) == 0 or earlier_payload.get('retryable_confirmed'):
                        # CAS against the live row, not the stale read: if
                        # another worker claimed this earlier notice after
                        # our SELECT, it is in flight and must not be
                        # dropped; this newer event waits for it instead.
                        dropped = session.query(PublicationDelivery).filter(
                            PublicationDelivery.id == earlier.id,
                            PublicationDelivery.status.in_(
                                (PublicationDeliveryStatus.PENDING.value,
                                 PublicationDeliveryStatus.RETRY.value)),
                        ).update({PublicationDelivery.status: PublicationDeliveryStatus.FAILED.value,
                                  PublicationDelivery.last_error: SUPERSEDED,
                                  PublicationDelivery.payload_json:
                                      {**earlier_payload, 'superseded_by': delivery_id}},
                                 synchronize_session=False)
                        if dropped:
                            changed = True
                            continue
                        session.expire(earlier)
                        if earlier.status == PublicationDeliveryStatus.PROCESSING.value:
                            if changed:
                                session.commit()
                            return {"bucket": "skipped",
                                    "item": {"channel_id": delivery.telegram_channel_id,
                                             "reason": "Earlier live notice in flight"}}
                        # SENT/FAILED meanwhile: already resolved, proceed.
                if changed:
                    session.commit()
                    session.expire_all()
                    delivery = session.query(PublicationDelivery).filter_by(id=delivery_id).one()
            if delivery.operation == PublicationDeliveryOperation.FOLLOWER_NOTICE.value \
                    and delivery.recommendation_id is not None \
                    and _is_edit_notice(delivery.payload_json):
                # Private analyst-edit groups keep the channel rule: a
                # later group never overtakes an earlier group still
                # unpublished — deferred by a 429 past this group's
                # due time, or unmergeable when this group was
                # enqueued. It waits; batch selection keeps the
                # waiting rows from starving the earlier group.
                earlier_private = session.query(PublicationDelivery).filter(
                    PublicationDelivery.recommendation_id == delivery.recommendation_id,
                    PublicationDelivery.telegram_channel_id == delivery.telegram_channel_id,
                    PublicationDelivery.operation
                    == PublicationDeliveryOperation.FOLLOWER_NOTICE.value,
                    PublicationDelivery.id != delivery_id,
                    PublicationDelivery.status.in_(
                        (PublicationDeliveryStatus.PENDING.value,
                         PublicationDeliveryStatus.RETRY.value,
                         PublicationDeliveryStatus.PROCESSING.value)),
                ).order_by(PublicationDelivery.id).all()
                if any(_is_edit_notice(row.payload_json)
                       and (_precedes(row, delivery)
                            or row.status
                            == PublicationDeliveryStatus.PROCESSING.value)
                       for row in earlier_private):
                    return {"bucket": "skipped",
                            "item": {"channel_id": delivery.telegram_channel_id,
                                     "reason": "Earlier analyst edit group still pending"}}
            # Atomic compare-and-set claim: only one worker can move the row from
            # PENDING/RETRY to PROCESSING. A loser (rowcount != 1) must not send.
            # The due instant is part of the claim itself, not only the early
            # read: a worker that read the row as due must not claim it after
            # another worker deferred it (Retry-After/backoff/grouping) in a
            # committed transaction. FAILED stays exempt only for the explicit
            # re-publish path, matching the early-read contract above.
            claimable = [
                PublicationDeliveryStatus.PENDING.value,
                PublicationDeliveryStatus.RETRY.value,
            ]
            if allow_failed_retry and not single_send:
                claimable.append(PublicationDeliveryStatus.FAILED.value)
            claim_now = datetime.now(timezone.utc)
            claim = session.query(PublicationDelivery).filter(
                PublicationDelivery.id == delivery_id,
                PublicationDelivery.status.in_(claimable),
                or_(PublicationDelivery.status == PublicationDeliveryStatus.FAILED.value,
                    PublicationDelivery.next_attempt_at.is_(None),
                    PublicationDelivery.next_attempt_at <= claim_now),
            )
            probe = self._pickup_trace
            measuring = probe is not None and probe.row_id == delivery_id
            if measuring:
                probe.mark(delivery_id, 'claim_started')
            claimed = claim.update(
                {
                    PublicationDelivery.status: PublicationDeliveryStatus.PROCESSING.value,
                    PublicationDelivery.attempts: func.coalesce(PublicationDelivery.attempts, 0) + 1,
                },
                synchronize_session=False,
            )
            if measuring:
                probe.mark(delivery_id, 'claim_sql_returned')
            session.commit()
            claimed_at = datetime.now(timezone.utc)
            if measuring and claimed == 1:
                probe.mark(delivery_id, 'claim_committed')
            if claimed != 1:
                session.expire_all()
                current = session.query(PublicationDelivery).filter_by(id=delivery_id).first()
                current_status = current.status if current is not None else None
                reason = {
                    PublicationDeliveryStatus.SENT.value: "Already sent",
                    PublicationDeliveryStatus.PROCESSING.value: "Already claimed (PROCESSING)",
                    PublicationDeliveryStatus.FAILED.value: "Terminal FAILED, not retried",
                }.get(current_status, f"Not claimable (status={current_status})")
                item = {"channel_id": delivery.telegram_channel_id, "reason": reason}
                due_at = _utc(current.next_attempt_at) if current is not None else None
                if (current_status in (PublicationDeliveryStatus.PENDING.value,
                                       PublicationDeliveryStatus.RETRY.value)
                        and due_at is not None and due_at > datetime.now(timezone.utc)):
                    # Deferred by another worker after our early read; the
                    # claim refused it and the schedule stands.
                    item = {"channel_id": delivery.telegram_channel_id,
                            "reason": "Not due yet", "next_attempt_at": due_at.isoformat()}
                OUTBOX_DELIVERIES_TOTAL.labels(operation=delivery.operation, status="SKIPPED").inc()
                return {"bucket": "skipped", "item": item}
            session.expire_all()
            delivery = session.query(PublicationDelivery).filter_by(id=delivery_id).one()
            # Stamp the send attempt before any Telegram contact: channel
            # reconciliation of an uncertain send must search a window
            # covering this instant, and an unstamped attempt can never
            # be proven absent (manual settlement only).
            delivery.payload_json = {
                **(delivery.payload_json or {}),
                'send_attempt_started_at': claim_now.isoformat(),
                'send_attempt_number': delivery.attempts,
            }
            session.commit()
            session.expire_all()
            delivery = session.query(PublicationDelivery).filter_by(id=delivery_id).one()
            recommendation_id = delivery.recommendation_id
            channel_id = delivery.telegram_channel_id
            operation = delivery.operation
            payload = delivery.payload_json or {}
            attempt = delivery.attempts
            enqueued_at = _utc(delivery.created_at)
            OUTBOX_ATTEMPTS_TOTAL.labels(operation=operation).inc()
            logger.info(
                "PublicationOutbox delivery processing delivery_id=%s recommendation_id=%s "
                "channel_id=%s operation=%s attempt=%s",
                delivery_id,
                recommendation_id,
                channel_id,
                operation,
                attempt,
            )

        reply_message_id = None
        send_started_at = telegram_confirmed_at = None
        acknowledgements = []
        ack_context = telegram_ack.set(acknowledgements if operation in {"CREATE", "UPDATE", REPLACE} else None)
        try:
            with session_scope() as session:
                if pinned_notice:
                    source = self._original_live_post(session, recommendation_id, channel_id)
                    pinned_create_id = payload.get('lifecycle_reply_create_id')
                    pinned_post_id = payload.get('lifecycle_reply_to')
                    if (not _valid_post_id(pinned_create_id) or not _valid_post_id(pinned_post_id)
                            or source != (pinned_create_id, pinned_post_id)):
                        raise NotificationReplyAnchorUnavailable()
                    target_message_id = pinned_post_id
                else:
                    existing = session.query(PublishedMessage).filter_by(
                        recommendation_id=recommendation_id,
                        telegram_channel_id=channel_id,
                    ).one_or_none()
                    target_message_id = existing.telegram_message_id if existing else None
                pinned = payload.get('ordered_spot_reply_to')
                if (ordered_notice or 'ordered_spot_reply_to' in payload) and (type(pinned) is not int or pinned <= 0
                                                                               or pinned != target_message_id):
                    raise OrderedSpotDestinationChanged()
                is_plan = getattr(recommendation_entity, 'native_order_kind', None) == 'PLAN'
                plan_delivery_id = None
                if is_plan and operation == PublicationDeliveryOperation.UPDATE.value:
                    from capitalguard.application.services.plan_source_access import resolve_plan_source

                    bound = resolve_plan_source(session, message_scope=(recommendation_id, channel_id, target_message_id))
                    if bound is None:
                        # Missing/stale published binding: repair it
                        # from the standing sent card and edit that
                        # card, instead of failing every attempt until
                        # the edit bound replaces the card.
                        bound = self._repair_plan_card_binding(
                            session, recommendation_id, channel_id)
                        if bound is not None:
                            target_message_id = bound.message_id
                            session.commit()
                    if bound is None:
                        raise PlanCardBindingUnresolved()
                    plan_delivery_id = bound.delivery_id
                # Face 2k identity for this channel: number assigned atomically
                # at first publication, stable across UPDATE/REPLY; event
                # replies carry no buttons.
                face_identity = {}
                card_snapshot = None
                if operation in (PublicationDeliveryOperation.CREATE.value,
                                 PublicationDeliveryOperation.UPDATE.value,
                                 PublicationDeliveryOperation.REPLY.value,
                                 PublicationDeliveryOperation.CLOSE.value, REPLACE):
                    # A CREATE/REPLACE card must not link to the standing
                    # card it replaces: that message is deleted after the
                    # replacement lands, so the link would point at a
                    # deleted post (item 27 repeat). Its own post id is
                    # unknown before sending; the channel link stands
                    # without a message id. UPDATE/REPLY/CLOSE keep the
                    # standing card id, which is the card itself.
                    face_identity = IdentityService.channel_face_identity(
                        session, recommendation_id, channel_id,
                        message_id=face_identity_message_id(
                            operation, target_message_id), ensure=True)
                    if operation in (PublicationDeliveryOperation.CREATE.value,
                                     PublicationDeliveryOperation.UPDATE.value, REPLACE):
                        # Dated edit-time price snapshot for the record depth;
                        # the face itself carries no current price, and the
                        # record button never reads a fresh quote at open.
                        read_quote = getattr(self.notifier, 'observed_trade_card_quote', None)
                        try:
                            quote = read_quote(recommendation_entity) if callable(read_quote) else None
                        except Exception:
                            quote = None
                        if quote is not None and not (
                                isinstance(getattr(quote, 'observed_at', None), datetime)
                                and all(isinstance(getattr(quote, attr, None), str)
                                        for attr in ('symbol', 'market', 'source'))
                                and _decimal_or_none(getattr(quote, 'price', None)) is not None):
                            quote = None
                        if quote is not None:
                            # Held in memory only: persisted with the SENT
                            # confirmation below, never for a failed edit.
                            card_snapshot = {
                                'price': str(quote.price), 'symbol': quote.symbol,
                                'market': quote.market, 'source': quote.source,
                                'observed_at': quote.observed_at.isoformat()}
                    session.commit()
                # The card being posted carries its own delivery id as the
                # follow/record link (CREATE and REPLACE alike); an UPDATE
                # carries the id of the card row currently standing.
                if is_plan and operation in (
                        PublicationDeliveryOperation.CREATE.value, REPLACE):
                    plan_delivery_id = delivery_id
                scalar_delivery_id = None
                if not is_plan and operation == PublicationDeliveryOperation.UPDATE.value and target_message_id is not None:
                    from capitalguard.application.services.scalar_source_access import resolve_scalar_source

                    bound = resolve_scalar_source(session, rec_id=recommendation_id, channel_id=channel_id, message_id=target_message_id)
                    scalar_delivery_id = bound.delivery_id if bound else None
            # An unbound scalar UPDATE passes no delivery id: binding changes
            # the record button only, never the face or its identity.
            source_options = {'plan_delivery_id': plan_delivery_id} if is_plan else (
                {'scalar_delivery_id': scalar_delivery_id} if scalar_delivery_id is not None else {}
            )
            if operation in (PublicationDeliveryOperation.CREATE.value,
                             PublicationDeliveryOperation.UPDATE.value, REPLACE):
                source_options = {**source_options, **face_identity}
                if operation in (PublicationDeliveryOperation.CREATE.value, REPLACE):
                    def _attempted_text_sink(text, _delivery_id=delivery_id,
                                             _attempt=attempt):
                        # Real CREATE/REPLACE rows are enqueued without
                        # payload text (the card is rendered at send
                        # time).  Stamp the exact rendered text durably
                        # before Telegram contact so channel
                        # reconciliation can match this attempt; a
                        # failure here raises pre-send (confirmed
                        # not-sent), never an uncertain duplicate.
                        if not isinstance(text, str) or not text:
                            raise RuntimeError('rendered card text unavailable')
                        stamp = datetime.now(timezone.utc)
                        with session_scope() as sink_session:
                            row = sink_session.query(PublicationDelivery).filter_by(
                                id=_delivery_id).with_for_update().one()
                            if (row.status != PublicationDeliveryStatus.PROCESSING.value
                                    or row.attempts != _attempt):
                                raise RuntimeError('delivery claim lost before send')
                            row.payload_json = {
                                **(row.payload_json or {}),
                                'text': text,
                                'attempted_text_at': stamp.isoformat(),
                                'send_attempt_started_at': stamp.isoformat(),
                                'send_attempt_number': _attempt,
                            }
                            sink_session.commit()
                    source_options['attempted_text_sink'] = _attempted_text_sink
                # Notifier doubles/older adapters may not accept face
                # identity kwargs; pass only what the callable declares.
                _fn = (self.notifier.post_to_channel
                       if operation in (PublicationDeliveryOperation.CREATE.value, REPLACE)
                       else self.notifier.edit_recommendation_card_by_ids)
                try:
                    _params = inspect.signature(_fn).parameters
                    if 'strict' in _params:
                        source_options['strict'] = True
                    if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in _params.values()):
                        source_options = {k: v for k, v in source_options.items() if k in _params}
                except (TypeError, ValueError) as exc:
                    logger.warning("notifier signature unreadable, passing face options: %s", type(exc).__name__)

            if operation in (PublicationDeliveryOperation.CREATE.value, REPLACE):
                from capitalguard.interfaces.telegram.keyboards import public_channel_keyboard

                keyboard = None if is_plan else public_channel_keyboard(
                    recommendation_entity.id, getattr(self.notifier, "bot_username", None),
                    scalar_delivery_id=delivery_id if operation in (PublicationDeliveryOperation.CREATE.value, REPLACE) else None,
                    record_ref=getattr(recommendation_entity, 'public_ref', None),
                )
                fn = self.notifier.post_to_channel
                if inspect.iscoroutinefunction(fn):
                    result = await fn(channel_id, recommendation_entity, keyboard, **source_options)
                else:
                    result = await asyncio.get_running_loop().run_in_executor(
                        None,
                        lambda: fn(channel_id, recommendation_entity, keyboard, **source_options),
                    )
                if not isinstance(result, tuple) or len(result) != 2:
                    raise TelegramNotConfirmed("Telegram notifier returned no message identifier")
                target_message_id = result[1]
            elif private_alert_code:
                text = payload.get("text")
                if not isinstance(text, str) or not text or type(channel_id) is not int or channel_id <= 0:
                    raise RuntimeError("Invalid private post alert")
                sent = await self.notifier.send_private_edit_alert_once(channel_id, text)
                if not isinstance(sent, tuple) or len(sent) != 2 or sent[0] != channel_id or not _valid_post_id(sent[1]):
                    raise TelegramNotConfirmed("private post alert not confirmed")
                target_message_id = sent[1]
            elif operation in (PublicationDeliveryOperation.FOLLOWER_NOTICE.value, DELIVERY_ALERT):
                text = str(payload.get('text') or '')
                if not text and plan_text:
                    body = plan_text.split(' ', 1)[1] if ' ' in plan_text else plan_text
                    text = f"📩 توصيتك {body}"
                if not text:
                    raise RuntimeError('Follower notice has no text')
                fn = self.notifier.send_private_text
                strict_options = {}
                try:
                    if 'strict' in inspect.signature(fn).parameters:
                        strict_options = {'strict': True}
                except (TypeError, ValueError) as exc:
                    _log_swallowed(logger, 'publication_outbox:notifier_signature', exc,
                                   level=logging.DEBUG)
                if inspect.iscoroutinefunction(fn):
                    sent = await fn(channel_id, text, **strict_options)
                else:
                    sent = await asyncio.get_running_loop().run_in_executor(
                        None, lambda: fn(channel_id, text, **strict_options))
                if not isinstance(sent, tuple) or len(sent) != 2:
                    raise TelegramNotConfirmed('follower notice not confirmed')
                target_message_id = sent[1]
            elif operation == PublicationDeliveryOperation.UPDATE.value:
                if target_message_id is None:
                    raise RuntimeError("Cannot update a channel without a published message")
                fn = self.notifier.edit_recommendation_card_by_ids
                args = (
                    channel_id,
                    target_message_id,
                    recommendation_entity,
                    getattr(self.notifier, "bot_username", "CapitalGuardBot"),
                )
                if inspect.iscoroutinefunction(fn):
                    confirmed = await fn(*args, **source_options)
                else:
                    confirmed = await asyncio.get_running_loop().run_in_executor(None, lambda: fn(*args, **source_options))
                if confirmed is not True:
                    raise TelegramNotConfirmed("edit not confirmed")
            elif operation in {
                PublicationDeliveryOperation.REPLY.value,
                PublicationDeliveryOperation.CLOSE.value,
            }:
                if target_message_id is None:
                    raise RuntimeError("Cannot reply to a channel without a published message")
                text = plan_text or str(payload.get("text") or "")
                if not text:
                    raise RuntimeError("Outbox reply payload is empty")
                text = append_display_number(text, face_identity.get('display_number'))
                fn = self.notifier.post_notification_reply
                args = (channel_id, target_message_id, text)
                reply_options = {'require_reply': True} if single_send else {}
                send_started_at = datetime.now(timezone.utc)
                if inspect.iscoroutinefunction(fn):
                    confirmed = await fn(*args, **reply_options)
                else:
                    confirmed = await asyncio.get_running_loop().run_in_executor(None, lambda: fn(*args, **reply_options))
                if not _valid_post_id(confirmed) or confirmed == target_message_id:
                    raise TelegramNotConfirmed("reply receipt unavailable")
                reply_message_id = confirmed
                telegram_confirmed_at = datetime.now(timezone.utc)
            else:
                raise RuntimeError(f"Unsupported publication operation: {operation}")

            # Record Telegram's acceptance durably BEFORE the SENT write:
            # if this process dies between acceptance and SENT, recovery
            # re-records the result instead of re-sending (outputs-C).
            try:
                with session_scope() as session:
                    accepted_row = session.query(PublicationDelivery).filter_by(id=delivery_id).one()
                    accepted_row.payload_json = {
                        **(accepted_row.payload_json or {}),
                        'telegram_accepted': {
                            'message_id': reply_message_id or target_message_id,
                            'reply_message_id': reply_message_id,
                            'at': datetime.now(timezone.utc).isoformat()}}
                    session.commit()
            except Exception as accept_exc:
                logger.warning("PublicationOutbox accepted-marker write failed delivery_id=%s error=%s",
                               delivery_id, _safe_error_code(accept_exc))
            # E-H4: Telegram already accepted the message. A failed ledger write must not fall into the send-failure
            # path below (RETRY would send a duplicate). Retry the write only; if it still fails the row stays
            # PROCESSING and the stale-lease recovery in process_due_once takes it, visibly.
            recorded = False
            write_attempts = 1 + len(self.SENT_WRITE_RETRY_DELAYS)
            for _write_try in range(write_attempts):
                if _write_try:
                    await asyncio.sleep(self.SENT_WRITE_RETRY_DELAYS[_write_try - 1])
                try:
                    with session_scope() as session:
                        delivery = session.query(PublicationDelivery).filter_by(id=delivery_id).with_for_update().one()
                        if pinned_notice and delivery.status != PublicationDeliveryStatus.PROCESSING.value:
                            # Recovery already sealed this delivery; do not relabel it or try sending again.
                            return {"bucket": "failed", "item": {"delivery_id": delivery_id,
                                                               "error": LIVE_SEND_UNCONFIRMED}}
                        delivery.status = PublicationDeliveryStatus.SENT.value
                        delivery.telegram_message_id = target_message_id
                        if operation in (PublicationDeliveryOperation.CREATE.value, REPLACE):
                            # The card just confirmed is the standing card: the
                            # published binding must name it, never a stale message
                            # id left by an earlier binding (a stale binding made
                            # every later plan-card edit fail until the card was
                            # replaced instead of edited).
                            existing = session.query(PublishedMessage).filter_by(
                                recommendation_id=recommendation_id,
                                telegram_channel_id=channel_id,
                            ).one_or_none()
                            if existing is None:
                                session.add(PublishedMessage(
                                    recommendation_id=recommendation_id,
                                    telegram_channel_id=channel_id,
                                    telegram_message_id=target_message_id))
                            else:
                                existing.telegram_message_id = target_message_id
                        if card_snapshot is not None and operation in {"CREATE", "UPDATE", REPLACE}:
                            delivery.payload_json = {**(delivery.payload_json or {}),
                                                     'card_snapshot': card_snapshot}
                        delivery.sent_at = datetime.now(timezone.utc)
                        if reply_message_id is not None:
                            update_payload = {**(delivery.payload_json or {}), 'telegram_reply_message_id': reply_message_id}
                            if live_notice and enqueued_at is not None and send_started_at is not None and telegram_confirmed_at is not None:
                                update_payload['outbox_timing'] = {
                                    'enqueued_at': enqueued_at.isoformat(), 'claimed_at': claimed_at.isoformat(),
                                    'send_started_at': send_started_at.isoformat(),
                                    'telegram_confirmed_at': telegram_confirmed_at.isoformat(),
                                }
                            delivery.payload_json = update_payload
                        if operation in {"CREATE", "UPDATE", REPLACE}:
                            settle_system_post(session, self, delivery, acknowledgements=acknowledgements, message_id=target_message_id)
                        if operation == REPLACE and (delivery.payload_json or {}).get('announce_repost'):
                            # Deleted-card repair: the repost notice replies
                            # to the NEW card and replaces the live event.
                            from capitalguard.interfaces.formatting.channel_lifecycle import event_line as _event_line
                            identity_row = session.query(Recommendation.asset, Recommendation.side).filter(
                                Recommendation.id == recommendation_id).one_or_none()
                            asset, side = identity_row if identity_row else (None, None)
                            self.enqueue_operation(
                                session, recommendation_id, [channel_id], 'REPLY',
                                f"repost:{delivery_id}",
                                payload={'text': _event_line(
                                    '⚠️', asset, side,
                                    'أُعيد نشر بطاقة التوصية · السجل محدّث')})
                        if operation == PublicationDeliveryOperation.CREATE.value:
                            # Final per-channel publish receipt to the analyst,
                            # in this same durable box (no parallel inbox):
                            # channel named, delivery state, post link as text.
                            self._enqueue_publish_receipt(
                                session, delivery, channel_id, target_message_id,
                                face_identity)
                        if (operation == PublicationDeliveryOperation.CREATE.value
                                and face_identity.get('channel_name')
                                and not face_identity.get('channel_url')):
                            # Private channel: the post link exists only now
                            # that the post id is known; one UPDATE puts the
                            # channel name link on the face.
                            self.enqueue_operation(
                                session, recommendation_id, [channel_id],
                                PublicationDeliveryOperation.UPDATE.value,
                                f'channel-link:{delivery_id}')
                        delivery.last_error = None
                        session.commit()
                    recorded = True
                    break
                except Exception as write_exc:
                    logger.error(
                        "PublicationOutbox SENT record failed after Telegram accepted delivery_id=%s try=%s error=%s",
                        delivery_id, _write_try + 1, _safe_error_code(write_exc),
                    )
            if not recorded:
                OUTBOX_DELIVERIES_TOTAL.labels(operation=operation, status="SENT_RECORD_FAILED").inc()
                return {"bucket": "failed", "item": {"channel_id": channel_id, "attempt": attempt, "error": "SENT_RECORD_FAILED"}}
            OUTBOX_DELIVERIES_TOTAL.labels(operation=operation, status="SENT").inc()
            logger.info(
                "PublicationOutbox delivery sent delivery_id=%s recommendation_id=%s "
                "channel_id=%s operation=%s message_id=%s reply_message_id=%s attempt=%s",
                delivery_id,
                recommendation_id,
                channel_id,
                operation,
                target_message_id,
                reply_message_id,
                attempt,
            )
            if live_notice:
                await self._delete_previous_live(delivery_id)
            if operation == REPLACE:
                await self._neutralize_replaced_original(delivery_id)
            return {"bucket": "success", "item": {"channel_id": channel_id, "attempt": attempt}}
        except Exception as exc:
            observed_at = datetime.now(timezone.utc) if isinstance(exc, TelegramReplyOriginalNotFound) else None
            from capitalguard.interfaces.telegram.ui_texts import CardBuildError

            card_build_failed = isinstance(exc, CardBuildError)
            destination_changed = isinstance(exc, OrderedSpotDestinationChanged)
            plan_binding_unresolved = isinstance(exc, PlanCardBindingUnresolved)
            anchor_unavailable = isinstance(exc, NotificationReplyAnchorUnavailable)
            retry_after = _retry_after_seconds(exc) if (
                isinstance(exc, TelegramRetryAfter) or type(exc).__name__ == 'RetryAfter') else None
            confirmed_rejected = isinstance(exc, TelegramSendRejected)
            unconfirmed = (operation != 'UPDATE'
                           and isinstance(exc, (TelegramSendUnconfirmed, TelegramNotConfirmed))) or (
                single_send and not (retry_after is not None or confirmed_rejected
                                     or anchor_unavailable or card_build_failed
                                     or destination_changed))
            limit = ATTEMPT_LIMITS.get(operation, 5)
            if self.max_attempts is not None:
                limit = min(limit, self.max_attempts)
            now = datetime.now(timezone.utc)
            # Confirmed-not-sent failures retry with spacing to the named
            # limit; Retry-After is honoured literally and never consumes
            # the limit (attempts counts contacts, confirmed_failures is
            # the limit's counter); unconfirmed sends are sealed.
            confirmed_prior = (payload or {}).get('confirmed_failures')
            if type(confirmed_prior) is not int or confirmed_prior < 0:
                confirmed_prior = max(0, (attempt or 1) - 1)
            confirmed_after = confirmed_prior + (0 if retry_after is not None else 1)
            if destination_changed or card_build_failed or anchor_unavailable or unconfirmed:
                next_status = PublicationDeliveryStatus.FAILED.value
            elif retry_after is not None:
                next_status = PublicationDeliveryStatus.RETRY.value
            elif confirmed_after >= limit:
                next_status = PublicationDeliveryStatus.FAILED.value
            else:
                next_status = PublicationDeliveryStatus.RETRY.value
            error_code = ("PLAN_CARD_BINDING_UNRESOLVED" if plan_binding_unresolved else
                          "ORDERED_SPOT_DESTINATION_CHANGED" if destination_changed else
                          "ORDERED_SPOT_SEND_UNCONFIRMED" if ordered_notice and unconfirmed else
                          LIVE_ANCHOR_BLOCKED if pinned_notice and anchor_unavailable else
                          private_alert_code if private_alert_code and unconfirmed else
                          LIVE_SEND_UNCONFIRMED if pinned_notice and unconfirmed else
                          "CARD_BUILD_FAILED" if card_build_failed else
                          "TELEGRAM_RETRY_AFTER" if retry_after is not None else
                          "TELEGRAM_SEND_REJECTED" if confirmed_rejected else
                          ({'CREATE': CREATE_SEND_UNCONFIRMED, REPLACE: REPLACE_SEND_UNCONFIRMED}.get(operation, PRIVATE_SEND_UNCONFIRMED) if unconfirmed else _safe_error_code(exc)))
            exhausted = (next_status == PublicationDeliveryStatus.FAILED.value
                         and not (destination_changed or anchor_unavailable))
            with session_scope() as session:
                delivery = session.query(PublicationDelivery).filter_by(id=delivery_id).with_for_update().one_or_none()
                if delivery and (not pinned_notice or delivery.status == PublicationDeliveryStatus.PROCESSING.value):
                    payload_now = dict(delivery.payload_json or {})
                    if operation == "UPDATE":
                        payload_now.setdefault('first_failed_at', now.isoformat())
                    payload_now['confirmed_failures'] = confirmed_after
                    if next_status == PublicationDeliveryStatus.RETRY.value:
                        payload_now['retryable_confirmed'] = True
                    delivery.payload_json = payload_now
                    delivery.status = next_status
                    delivery.last_error = error_code
                    if retry_after is not None:
                        # Literal Retry-After for every path; no head-of-line
                        # sleep and no ignoring the flood limit.
                        delivery.next_attempt_at = now + timedelta(seconds=retry_after)
                    elif unconfirmed:
                        # Sealed uncertain: due for automatic channel
                        # reconciliation now, not a send retry.
                        delivery.next_attempt_at = now
                    elif operation == "UPDATE":
                        delivery.next_attempt_at = now + timedelta(
                            seconds=min(240, 30 * 2 ** max(0, attempt - 1)))
                    else:
                        delivery.next_attempt_at = now + timedelta(
                            seconds=min(300, 5 * 2 ** max(0, attempt - 1)))
                    if next_status == PublicationDeliveryStatus.RETRY.value:
                        # Stamp the deferral on the content itself:
                        # if these edits later regroup or merge into
                        # another row, the deferral travels with them
                        # and no fresh row sends them early.
                        payload_now['retry_deferred_until'] = \
                            delivery.next_attempt_at.isoformat()
                        delivery.payload_json = payload_now
                    if operation == "UPDATE":
                        settle_system_post(session, self, delivery)
                        first_failed = payload_now.get('first_failed_at')
                        try:
                            first_at = datetime.fromisoformat(first_failed) if first_failed else now
                        except ValueError:
                            first_at = now
                        if first_at.tzinfo is None:
                            first_at = first_at.replace(tzinfo=timezone.utc)
                        if (now - first_at).total_seconds() >= EDIT_COMPLETION_BOUND_SECONDS:
                            # Completion bound reached: a correct replacement
                            # card, original neutralized or containment
                            # declared — never a late edit alone.
                            self._enqueue_replacement(session, delivery,
                                                      reason='edit_bound')
                            delivery.status = PublicationDeliveryStatus.FAILED.value
                            delivery.last_error = 'EDIT_BOUND_REPLACED'
                            next_status = delivery.status
                            exhausted = False
                    if pinned_notice and isinstance(exc, TelegramReplyOriginalNotFound):
                        try:
                            # A secondary notification must not roll back the original failure state.
                            with session.begin_nested():
                                record_unavailable_reply_anchor(session, self, delivery, channel_id=channel_id,
                                    message_id=pinned_post_id, create_id=pinned_create_id, observed_at=observed_at)
                        except Exception as alert_exc:
                            logger.warning("Private post absence evidence not queued: %s", _safe_error_code(alert_exc))
                    if exhausted and not card_build_failed:
                        self._enqueue_delivery_alarm(
                            session, delivery,
                            kind='unconfirmed' if unconfirmed else 'exhausted',
                            reason_ar='')  # reason derived from the row's last_error
                    session.commit()
            OUTBOX_DELIVERIES_TOTAL.labels(operation=operation, status=next_status).inc()
            logger.warning(
                "PublicationOutbox delivery %s delivery_id=%s recommendation_id=%s "
                "channel_id=%s operation=%s attempt=%s error=%s",
                next_status,
                delivery_id,
                recommendation_id,
                channel_id,
                operation,
                attempt,
                error_code,
            )
            if card_build_failed:
                await self._notify_analyst_card_build_failed(recommendation_id, channel_id, operation)
                admin = self._admin_chat_id()
                if admin:
                    with session_scope() as session:
                        failed_row = session.query(PublicationDelivery).filter_by(id=delivery_id).first()
                        if failed_row is not None:
                            self._enqueue_delivery_alarm(
                                session, failed_row, kind='exhausted',
                                reason_ar='',  # reason derived from the row's last_error
                                recipients_override={admin})
                            session.commit()
            return {
                "bucket": "retry" if next_status == PublicationDeliveryStatus.RETRY.value else "failed",
                "item": {
                    "channel_id": channel_id,
                    "attempt": attempt,
                    "error": error_code,
                },
            }
        finally:
            telegram_ack.reset(ack_context)

    @staticmethod
    def queue_snapshot(session: Session, processing_older_than_seconds: Optional[float] = None) -> Dict[str, Any]:
        """Read-only queue visibility. No lease/threshold policy is implied.

        counts_by_status: rows per status. processing_oldest_updated_at: oldest updated_at among
        PROCESSING rows (updated_at is bumped on every claim/update, but it is a row-touch time,
        not a lease). When processing_older_than_seconds is given by the caller, also returns how
        many PROCESSING rows have not been touched for longer than that.
        """
        rows = session.query(PublicationDelivery.status, func.count(PublicationDelivery.id)).group_by(
            PublicationDelivery.status
        ).all()
        processing = PublicationDeliveryStatus.PROCESSING.value
        oldest = session.query(func.min(PublicationDelivery.updated_at)).filter(
            PublicationDelivery.status == processing
        ).scalar()
        snapshot: Dict[str, Any] = {
            "counts_by_status": {status: int(count) for status, count in rows},
            "processing_oldest_updated_at": oldest,
        }
        if processing_older_than_seconds is not None:
            cutoff = datetime.now(timezone.utc) - timedelta(seconds=float(processing_older_than_seconds))
            snapshot["processing_older_than_count"] = session.query(func.count(PublicationDelivery.id)).filter(
                PublicationDelivery.status == processing,
                PublicationDelivery.updated_at < cutoff,
            ).scalar() or 0
        return snapshot

    def recover_stale_processing(self) -> int:
        """Stale PROCESSING (600s since last touch, no owner lease):
        - Telegram acceptance was recorded (marker, or the channel binding
          already carries this row's message id) but SENT was not:
          re-record the result and its owed side effects, never re-send.
          A recovered REPLACE still owes original neutralization, which
          maintenance/process_due_once completes exactly once.
        - Any other attempted send with no acceptance record (CREATE and
          REPLACE cards included): Telegram may already hold the message,
          so seal unconfirmed, alarm, never blindly re-publish (no proven
          channel-reading source exists to reconcile against).
        - Only the idempotent card UPDATE returns to RETRY, inside the
          confirmed-failure limit (Retry-After contacts never consume it).
        """
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=float(self.processing_lease_seconds))
        recovered = 0
        with session_scope() as session:
            # Bounded oldest-first: a crash backlog drains over sweeps
            # instead of one unbounded full-payload fetch.
            rows = session.query(PublicationDelivery).filter(
                PublicationDelivery.status == PublicationDeliveryStatus.PROCESSING.value,
                PublicationDelivery.updated_at < cutoff,
            ).order_by(PublicationDelivery.updated_at.asc(),
                       PublicationDelivery.id.asc()).limit(50) \
                .with_for_update(skip_locked=True).all()
            for row in rows:
                if _is_ops_drill_payload(row.payload_json):
                    continue
                attempted = (row.attempts or 0) > 0
                accepted = (row.payload_json or {}).get('telegram_accepted')
                if not (isinstance(accepted, dict) and _valid_post_id(accepted.get('message_id'))):
                    accepted = None
                    if attempted and row.operation in ('CREATE', REPLACE) and _valid_post_id(row.telegram_message_id):
                        published = session.query(PublishedMessage).filter_by(
                            recommendation_id=row.recommendation_id,
                            telegram_channel_id=row.telegram_channel_id).one_or_none()
                        if published is not None and published.telegram_message_id == row.telegram_message_id:
                            accepted = {'message_id': row.telegram_message_id,
                                        'reply_message_id': None}
                if attempted and accepted is not None:
                    if row.operation in ('REPLY', 'CLOSE'):
                        row.payload_json = {**(row.payload_json or {}),
                                            'telegram_reply_message_id': accepted.get('reply_message_id') or accepted['message_id']}
                        published = session.query(PublishedMessage).filter_by(
                            recommendation_id=row.recommendation_id,
                            telegram_channel_id=row.telegram_channel_id).one_or_none()
                        row.telegram_message_id = published.telegram_message_id if published else accepted['message_id']
                    elif row.operation in ('CREATE', REPLACE):
                        row.telegram_message_id = accepted['message_id']
                        published = session.query(PublishedMessage).filter_by(
                            recommendation_id=row.recommendation_id,
                            telegram_channel_id=row.telegram_channel_id).one_or_none()
                        if published is None:
                            session.add(PublishedMessage(
                                recommendation_id=row.recommendation_id,
                                telegram_channel_id=row.telegram_channel_id,
                                telegram_message_id=accepted['message_id']))
                        else:
                            # Recovered CREATE/REPLACE acceptance: this
                            # card stands, so the binding names it even
                            # over a stale earlier message id.
                            published.telegram_message_id = accepted['message_id']
                    else:
                        row.telegram_message_id = accepted['message_id']
                    row.status = PublicationDeliveryStatus.SENT.value
                    row.sent_at = row.sent_at or datetime.now(timezone.utc)
                    row.last_error = None
                    session.flush()
                    if row.operation == REPLACE and (row.payload_json or {}).get('announce_repost'):
                        identity_row = session.query(Recommendation.asset, Recommendation.side).filter(
                            Recommendation.id == row.recommendation_id).one_or_none()
                        asset, side = identity_row if identity_row else (None, None)
                        self.enqueue_operation(
                            session, row.recommendation_id, [row.telegram_channel_id], 'REPLY',
                            f"repost:{row.id}",
                            payload={'text': event_line(
                                '⚠️', asset, side,
                                'أُعيد نشر بطاقة التوصية · السجل محدّث')})
                    if row.operation == 'CREATE':
                        identity = IdentityService.channel_face_identity(
                            session, row.recommendation_id, row.telegram_channel_id,
                            message_id=accepted['message_id'], ensure=True)
                        if identity.get('channel_name') and not identity.get('channel_url'):
                            self.enqueue_operation(
                                session, row.recommendation_id, [row.telegram_channel_id],
                                PublicationDeliveryOperation.UPDATE.value,
                                f'channel-link:{row.id}')
                    OUTBOX_DELIVERIES_TOTAL.labels(operation=row.operation, status=row.status).inc()
                    recovered += 1
                    continue
                limit = ATTEMPT_LIMITS.get(row.operation, 5)
                if self.max_attempts is not None:
                    limit = min(limit, self.max_attempts)
                confirmed = (row.payload_json or {}).get('confirmed_failures')
                if type(confirmed) is not int or confirmed < 0:
                    confirmed = max(0, (row.attempts or 0) - 1) if attempted else 0
                if not attempted:
                    row.status = PublicationDeliveryStatus.RETRY.value
                    row.last_error = "STALE_PROCESSING"
                elif row.operation == "UPDATE" and confirmed < limit:
                    row.status = PublicationDeliveryStatus.RETRY.value
                    row.last_error = "STALE_PROCESSING"
                    settle_system_post(session, self, row)
                elif row.operation == "UPDATE":
                    row.status = PublicationDeliveryStatus.FAILED.value
                    row.last_error = "STALE_PROCESSING"
                    settle_system_post(session, self, row)
                    self._enqueue_delivery_alarm(
                        session, row, kind='exhausted',
                        reason_ar='')  # reason derived from the row's last_error
                else:
                    row.status = PublicationDeliveryStatus.FAILED.value
                    row.last_error = _unconfirmed_code(row)
                    if row.operation != DELIVERY_ALERT:
                        self._enqueue_delivery_alarm(
                            session, row, kind='unconfirmed',
                            reason_ar='')  # reason derived from the row's last_error
                row.next_attempt_at = datetime.now(timezone.utc)
                OUTBOX_DELIVERIES_TOTAL.labels(operation=row.operation, status=row.status).inc()
                logger.warning(
                    "PublicationOutbox stale PROCESSING delivery_id=%s operation=%s attempts=%s -> %s error=%s",
                    row.id, row.operation, row.attempts, row.status, row.last_error,
                )
                recovered += 1
            session.commit()
        return recovered

    def recover_private_notice_intents(self, session, *, limit=50) -> int:
        """Enqueue durable private-notice intents whose original staging
        insert failed inside the event transaction (the intent committed
        atomically with the event: a follower intent in its
        UserTradeEvent.event_data, an analyst intent in the
        RecommendationEvent.event_data of its financial event). Each
        intent is isolated by savepoint: a still-failing intent stays
        pending for the next sweep and never poisons the others or the
        maintenance transaction. Enqueue uses the intent's own event key,
        so a fallback that already created the row is deduplicated, and
        the intent is marked enqueued (or superseded, when a later event
        in its scope was already saved) in this same transaction.

        Recovery is ordered by the financial event, newest first within
        each supersede scope: when activation and final-target deposits
        both failed, the final target is enqueued first and the older
        activation then supersedes itself against it, instead of the
        activation's new delivery row id making it look newer than the
        final target. If the newest intent of a scope still fails, its
        older intents stay pending for the next sweep rather than being
        sent as the newest. Analyst edits are the one exception,
        oldest first within their scope: edits group on the anchored
        60-second window (earliest edit anchors the group), so
        recovering them in occurrence order makes the same groups the
        successful-deposit path made, and edits never stale each
        other, so no older edit can pose as the newest event."""
        try:
            trade_rows = session.query(UserTradeEvent).filter(
                UserTradeEvent.event_type == 'PRIVATE_NOTICE_INTENT',
                UserTradeEvent.event_data['private_notice_intent']['state'].as_string()
                == 'pending',
            ).order_by(UserTradeEvent.id.desc()).limit(limit).all()
            rec_rows = session.query(RecommendationEvent).filter(
                RecommendationEvent.event_data['private_notice_intent']['state'].as_string()
                == 'pending',
            ).order_by(RecommendationEvent.id.desc()).limit(limit).all()
        except Exception as exc:
            logger.warning("PublicationOutbox notice-intent scan failed error=%s",
                           _safe_error_code(exc))
            session.rollback()
            return 0

        def _intent_order(entry):
            row, row_trade_id, _row_rec_id = entry
            intent = (row.event_data or {}).get('private_notice_intent') or {}
            scope = str(intent.get('supersede_scope')
                        or f"trade:{intent.get('user_trade_id') or row_trade_id}")
            seq = intent.get('notice_event_seq')
            # A legacy intent without the stamp orders by its own row:
            # it was written inside its financial event's transaction,
            # so its id sits between that event and the next one.
            seq = seq if type(seq) is int else row.id
            if scope.startswith('analyst-edit:'):
                return (scope, seq, row.id)
            return (scope, -seq, -row.id)

        rows = sorted([(row, row.user_trade_id, None) for row in trade_rows]
                      + [(row, None, row.recommendation_id) for row in rec_rows],
                      key=_intent_order)
        recovered = 0
        failed_scopes = set()
        for row, row_trade_id, row_rec_id in rows:
            intent = (row.event_data or {}).get('private_notice_intent') or {}
            scope = str(intent.get('supersede_scope')
                        or f"trade:{intent.get('user_trade_id') or row_trade_id}")
            if scope in failed_scopes:
                continue
            try:
                with session.begin_nested():
                    chat_id = intent.get('recipient_chat_id')
                    if (type(chat_id) is not int or chat_id <= 0) and row_trade_id:
                        chat_id = (session.query(User.telegram_user_id)
                                   .join(UserTrade, UserTrade.user_id == User.id)
                                   .filter(UserTrade.id == row_trade_id)
                                   .scalar())
                    if type(chat_id) is not int or chat_id <= 0:
                        raise RuntimeError('notice intent has no recipient yet')
                    title = str(intent.get('title') or '')
                    detail = str(intent.get('detail') or '')
                    if not title and not detail:
                        raise RuntimeError('notice intent has no substance')
                    trade_id = intent.get('user_trade_id') or row_trade_id
                    payload = {'supersede_scope':
                               intent.get('supersede_scope') or f"trade:{trade_id}",
                               'recovered_notice_intent': True,
                               'notice_intent_id': row.id}
                    if type(intent.get('notice_event_watermark')) is int:
                        payload['notice_event_watermark'] = intent['notice_event_watermark']
                    # The financial event this intent belongs to; a
                    # legacy intent orders by its own row (written in
                    # its event's transaction, between that event and
                    # the next), never by the new delivery row id.
                    seq = intent.get('notice_event_seq')
                    payload['notice_event_seq'] = seq if type(seq) is int else row.id
                    # When the event occurred, for the edit grouping
                    # window and for judging stamp-less legacy rows:
                    # the intent's own stamp, else its financial
                    # event's timestamp (a legacy intent without the
                    # stamp still names that event), else this row's.
                    event_at = _notice_event_time(intent)
                    if event_at is None:
                        model = (UserTradeEvent if row_trade_id
                                 or scope.startswith('trade:')
                                 else RecommendationEvent)
                        event_at = _utc(session.query(
                            model.event_timestamp).filter(
                                model.id == payload['notice_event_seq']
                            ).scalar()) or _utc(row.event_timestamp)
                    if event_at is not None:
                        payload['notice_event_at'] = event_at.isoformat()
                    for extra in ('notice_kind', 'edits'):
                        if intent.get(extra):
                            payload[extra] = intent[extra]
                    delivery = self.enqueue_private_notice(
                        session, recipient_chat_id=chat_id,
                        text=f"{title}\n{detail}" if detail else title,
                        event_key=str(intent.get('event_key')
                                      or f"follower-event:{row.id}"),
                        recommendation_id=intent.get('recommendation_id') or row_rec_id,
                        user_trade_id=trade_id,
                        payload=payload)
                    state = ('superseded'
                             if delivery.status == PublicationDeliveryStatus.FAILED.value
                             and delivery.last_error == SUPERSEDED else 'enqueued')
                    row.event_data = {**(row.event_data or {}),
                                      'private_notice_intent': {
                                          **intent, 'state': state,
                                          'delivery_id': delivery.id}}
                    session.flush()
                recovered += 1
            except Exception as exc:
                # The rest of this scope waits for the next sweep, in
                # its recovery order: sending one now would present a
                # stale event as newest (or split an edit group).
                failed_scopes.add(scope)
                logger.warning(
                    "PublicationOutbox notice-intent recovery deferred event_id=%s error=%s",
                    row.id, _safe_error_code(exc))
        return recovered

    def _maintenance(self):
        """Resume-from-recorded-state sweep, run with every collection:
        stuck publish (>2min) tries deleting the previous live event;
        card edit past its 10-minute completion bound gets a replacement;
        a confirmed live event whose predecessor delete never ran (crash
        between publish and delete) is reconciled; a confirmed replacement
        whose original neutralization never ran (crash after acceptance)
        is completed. Returns (previous-delete ids, replacement ids) to
        run outside the DB transaction.

        Resource contract (2026-12-28): every scan below selects only
        the id and the payload keys it judges, filtered in SQL, never
        payload_json whole — the full-row form moved ~1.45GB/day over
        the metered Neon link. A full row is fetched only for a row
        that actually needs mutation (a due edit replacement, a
        reopened neutralization), which is rare. Filtering before the
        limit also ends window starvation: an actionable row older
        than the newest 50/100 settled rows is now found instead of
        being hidden behind them forever."""
        now = datetime.now(timezone.utc)
        delete_ids = []
        replace_ids = []
        with session_scope() as session:
            # A private notice whose staging insert failed left a durable
            # intent with its event; enqueue it before collecting due work
            # so this same pass can deliver it.
            self.recover_private_notice_intents(session)
            stuck = session.query(
                PublicationDelivery.id,
                _payload_key('ops_drill_row'),
                _payload_key('ordered_spot_notice'),
                _payload_key('previous_live_outcome'),
            ).filter(
                PublicationDelivery.operation.in_(_CHANNEL_NOTICE_OPERATIONS),
                PublicationDelivery.status.in_((PublicationDeliveryStatus.PENDING.value,
                                                PublicationDeliveryStatus.RETRY.value)),
                PublicationDelivery.created_at < now - timedelta(seconds=PUBLISH_STUCK_DELETE_SECONDS),
                _payload_flag_not_set('ops_drill_row'),
                _payload_flag_not_set('ordered_spot_notice'),
                _payload_key_missing('plan_event_id'),
                _payload_key_missing('previous_live_outcome'),
            ).order_by(PublicationDelivery.id.asc()).limit(50).all()
            for row_id, ops_drill, ordered_spot, previous_outcome in stuck:
                if ops_drill or ordered_spot is True or previous_outcome:
                    continue
                delete_ids.append(row_id)
            edits = session.query(
                PublicationDelivery.id,
                PublicationDelivery.status,
                _payload_key('ops_drill_row'),
                _payload_key('first_failed_at'),
                _payload_key('replacement_enqueued'),
            ).filter(
                PublicationDelivery.operation == 'UPDATE',
                PublicationDelivery.status.in_((PublicationDeliveryStatus.PENDING.value,
                                                PublicationDeliveryStatus.RETRY.value,
                                                PublicationDeliveryStatus.FAILED.value)),
                _payload_flag_not_set('ops_drill_row'),
                # Match the Python emptiness check below in SQL, so an
                # empty-string first_failed_at (no writer stores one;
                # hardening) cannot occupy the limit-100 window and
                # starve a due edit behind it.
                _payload_key_text('first_failed_at').isnot(None),
                _payload_key_text('first_failed_at') != '',
                _payload_flag_not_set('replacement_enqueued'),
            ).order_by(PublicationDelivery.id.asc()).limit(100).all()
            for row_id, status, ops_drill, first_failed, replacement_enqueued in edits:
                if ops_drill or not first_failed or replacement_enqueued:
                    continue
                try:
                    first_at = datetime.fromisoformat(first_failed)
                except (TypeError, ValueError) as exc:
                    _log_swallowed(logger, 'publication_outbox:edit_first_failed_parse', exc,
                                   level=logging.WARNING)
                    continue
                if first_at.tzinfo is None:
                    first_at = first_at.replace(tzinfo=timezone.utc)
                if (now - first_at).total_seconds() >= EDIT_COMPLETION_BOUND_SECONDS:
                    # Due: only now fetch the full row to mutate it.
                    row = session.query(PublicationDelivery).filter_by(id=row_id).one()
                    payload = row.payload_json or {}
                    if _is_ops_drill_payload(payload) or payload.get('replacement_enqueued'):
                        continue
                    self._enqueue_replacement(session, row, reason='edit_bound')
                    row.payload_json = {**payload, 'replacement_enqueued': True}
                    if row.status != PublicationDeliveryStatus.FAILED.value:
                        row.status = PublicationDeliveryStatus.FAILED.value
                        row.last_error = 'EDIT_BOUND_REPLACED'
            sent_live = session.query(
                PublicationDelivery.id,
                _payload_key('ops_drill_row'),
                _payload_key('ordered_spot_notice'),
                _payload_key('previous_live_outcome'),
                _payload_key('previous_live_message_id'),
                _payload_key('previous_live_delivery_id'),
                _payload_key('previous_live_pending_delivery_id'),
            ).filter(
                PublicationDelivery.operation.in_(_CHANNEL_NOTICE_OPERATIONS),
                PublicationDelivery.status == PublicationDeliveryStatus.SENT.value,
                _payload_flag_not_set('ops_drill_row'),
                _payload_flag_not_set('ordered_spot_notice'),
                _payload_key_missing('plan_event_id'),
                _payload_key_missing('previous_live_outcome'),
                or_(
                    _payload_key_text('previous_live_message_id').isnot(None),
                    _payload_key_text('previous_live_delivery_id').isnot(None),
                    _payload_key_text('previous_live_pending_delivery_id').isnot(None),
                ),
            ).order_by(PublicationDelivery.id.desc()).limit(50).all()
            for (row_id, ops_drill, ordered_spot, previous_outcome,
                 previous_message_id, previous_delivery_id,
                 previous_pending_id) in sent_live:
                if ops_drill or ordered_spot is True or previous_outcome:
                    continue
                if previous_message_id or previous_delivery_id or previous_pending_id:
                    delete_ids.append(row_id)
            replacements = session.query(
                PublicationDelivery.id,
                PublicationDelivery.recommendation_id,
                PublicationDelivery.telegram_channel_id,
                PublicationDelivery.telegram_message_id,
                _payload_key('ops_drill_row'),
                _payload_key('original_neutralization'),
            ).filter(
                PublicationDelivery.operation == REPLACE,
                PublicationDelivery.status == PublicationDeliveryStatus.SENT.value,
                _payload_flag_not_set('ops_drill_row'),
                or_(
                    _payload_key_missing('original_neutralization'),
                    _payload_key_text('original_neutralization') == 'no_original',
                ),
            ).order_by(PublicationDelivery.id.desc()).limit(50).all()
            for (row_id, recommendation_id, channel_id, message_id,
                 ops_drill, outcome) in replacements:
                if ops_drill:
                    continue
                if not outcome:
                    replace_ids.append(row_id)
                elif outcome == 'no_original':
                    # An original CREATE recorded only after this verdict
                    # (it was in flight during neutralization) reopens it.
                    standing = session.query(PublicationDelivery.id).filter(
                        PublicationDelivery.recommendation_id == recommendation_id,
                        PublicationDelivery.telegram_channel_id == channel_id,
                        PublicationDelivery.operation.in_(
                            (PublicationDeliveryOperation.CREATE.value, REPLACE)),
                        PublicationDelivery.status == PublicationDeliveryStatus.SENT.value,
                        PublicationDelivery.id != row_id,
                        PublicationDelivery.telegram_message_id.isnot(None),
                        PublicationDelivery.telegram_message_id != message_id,
                    ).first()
                    if standing is not None:
                        row = session.query(PublicationDelivery).filter_by(id=row_id).one()
                        payload = row.payload_json or {}
                        row.payload_json = {k: v for k, v in payload.items()
                                            if k != 'original_neutralization'}
                        replace_ids.append(row_id)
            session.commit()
        return delete_ids, replace_ids

    def _due_batch(self, session, deliveries, now, limit):
        """Choose one due batch without letting sequence-blocked rows
        starve their blocker.

        A later analyst-edit group waits for an earlier group still
        unpublished (channel and private alike), a live notice waits
        for an earlier one in flight, and a PLAN notice waits for the
        earlier PLAN step. Such a waiting row sends nothing this
        sweep, so it must not consume a batch slot its blocker needs:
        a full batch of waiting groups once re-selected itself every
        sweep and kept the older group — due later only because a
        429 deferred it — outside the batch forever, even after the
        deferral expired. Blocked rows are left out unless their
        immediate predecessor rides in this same batch ahead of
        them, in which case they follow it in occurrence order —
        edit groups are ordered by when their edits occurred, never
        by the row a regrouping left them on — and send once it
        has. A blocker that is due but fell outside the fetched
        window is pulled into the pool; one still deferred is not,
        so no deferral is bypassed and its waiting rows simply free
        their slots for other work.
        """
        def sequence_key(row):
            if _is_live_channel_notice(row) \
                    and not _sequence_exempt(row.payload_json):
                return ('channel', row.recommendation_id,
                        row.telegram_channel_id)
            if row.operation == PublicationDeliveryOperation.FOLLOWER_NOTICE.value \
                    and row.recommendation_id is not None \
                    and _is_edit_notice(row.payload_json):
                return ('private', row.recommendation_id,
                        row.telegram_channel_id)
            if row.operation == PublicationDeliveryOperation.REPLY.value \
                    and _valid_post_id((row.payload_json or {}).get('plan_event_id')) \
                    and ':event:plan-event:' in (row.idempotency_key or ''):
                return ('plan', row.recommendation_id,
                        row.telegram_channel_id)
            return None

        sequences = {}
        for row in deliveries:
            key = sequence_key(row)
            if key is not None:
                sequences.setdefault(key, []).append(row)
        pool = {row.id: row for row in deliveries}
        blockers = {}
        for key, candidates in sequences.items():
            kind, recommendation_id, channel_id = key
            operations = (_CHANNEL_NOTICE_OPERATIONS if kind != 'private'
                          else (PublicationDeliveryOperation.FOLLOWER_NOTICE.value,))
            query = session.query(PublicationDelivery).filter(
                PublicationDelivery.recommendation_id == recommendation_id,
                PublicationDelivery.telegram_channel_id == channel_id,
                PublicationDelivery.operation.in_(operations),
                PublicationDelivery.status.in_(
                    (PublicationDeliveryStatus.PENDING.value,
                     PublicationDeliveryStatus.RETRY.value,
                     PublicationDeliveryStatus.PROCESSING.value)),
            )
            if kind == 'plan':
                # Plan steps order by row id; an edit group's blocker
                # may sit on a larger row than the group waiting on
                # it (recovered (0,40) beside (80)), so no id bound
                # may hide it from the channel/private sequences.
                query = query.filter(PublicationDelivery.id <= max(
                    row.id for row in candidates))
                prefix = candidates[0].idempotency_key.split('plan-event:')[0] \
                    + 'plan-event:'
                query = query.filter(
                    PublicationDelivery.idempotency_key.like(prefix + '%'))
            sequence_rows = {row.id: row for row in query.all()}
            for row in candidates:
                sequence_rows.setdefault(row.id, row)
            waiting = {}
            for row in sequence_rows.values():
                if kind == 'plan':
                    earlier = [other for other in sequence_rows.values()
                               if other.id < row.id]
                    others = earlier
                else:
                    # Occurrence, not the row a notice sits on,
                    # decides who precedes whom in the channel and
                    # private sequences.
                    others = [other for other in sequence_rows.values()
                              if other.id != row.id]
                    earlier = [other for other in others
                               if _precedes(other, row)]
                if kind == 'channel':
                    # A notice in flight serializes the sequence
                    # whichever event occurred first, matching the
                    # delivery guard; a pending predecessor blocks
                    # only an edit group behind an edit group.
                    waiting_on = [other for other in others
                                  if not _ordered_spot_payload(other.payload_json)
                                  and not _sequence_exempt(other.payload_json)
                                  and (other.status
                                       == PublicationDeliveryStatus.PROCESSING.value
                                       or (other in earlier
                                           and _is_edit_notice(other.payload_json)
                                           and _is_edit_notice(row.payload_json)))]
                elif kind == 'private':
                    waiting_on = [other for other in others
                                  if _is_edit_notice(other.payload_json)
                                  and (other in earlier
                                       or other.status
                                       == PublicationDeliveryStatus.PROCESSING.value)]
                else:
                    waiting_on = earlier
                if waiting_on:
                    # The immediate predecessor is the blocker: it
                    # could only publish after everything before it,
                    # so waiting on it alone keeps the whole chain
                    # in order, and a deferred predecessor excludes
                    # this row even when an earlier group is due.
                    blocker_key = ((lambda other: other.id)
                                   if kind == 'plan' else _notice_order_key)
                    waiting[row.id] = max(waiting_on, key=blocker_key).id
            # Only a candidate and the blocker chain it waits on take
            # part in selection; other sequence rows keep their
            # established fate (e.g. supersede) untouched. A due
            # blocker outside the fetched window is pulled in, a
            # still-deferred one is not.
            frontier = [row.id for row in candidates]
            while frontier:
                row_id = frontier.pop()
                if row_id in blockers or row_id not in waiting:
                    continue
                blockers[row_id] = waiting[row_id]
                frontier.append(waiting[row_id])
            for row_id in set(blockers.values()):
                row = sequence_rows.get(row_id)
                if row is not None and row.status in (
                        PublicationDeliveryStatus.PENDING.value,
                        PublicationDeliveryStatus.RETRY.value) \
                        and (_utc(row.next_attempt_at) or now) <= now:
                    pool.setdefault(row.id, row)
        # Priority wave first; inside a class occurrence order, so a
        # recovered edit group keeps its place ahead of the later
        # group even when it sits on the larger row.
        order = lambda row: (_notice_priority(row.operation, row.payload_json),
                             _notice_order_key(row))
        batch = sorted((row for row in pool.values()
                        if row.id not in blockers), key=order)[:limit]
        # Riders follow their blocker in the same batch; admitting
        # one can admit the next in its chain, so repeat until the
        # batch fills or no waiting row's blocker rides in it.
        while len(batch) < limit:
            batch_ids = {row.id for row in batch}
            riders = sorted((row for row in pool.values()
                             if row.id not in batch_ids
                             and blockers.get(row.id) in batch_ids),
                            key=order)
            if not riders:
                break
            batch = sorted(batch + riders[:limit - len(batch)], key=order)
        return batch

    def _collect_due_work(self, limit: int, *, scan: PickupScan | None = None) -> list[tuple[int, int]]:
        if scan is not None:
            scan.thread_started = pickup_stamp()
        # The worker's maintenance/collection reads may wait on the database.
        # Keep the sessions and their cleanup within the same calling thread.
        self.recover_stale_processing()
        try:
            (self._pending_previous_deletes,
             self._pending_replacements) = self._maintenance()
        except Exception as exc:
            logger.warning("PublicationOutbox maintenance failed error=%s", _safe_error_code(exc))
            self._pending_previous_deletes = []
            self._pending_replacements = []
        with session_scope() as session:
            now = datetime.now(timezone.utc)
            if scan is not None:
                scan.query_started = pickup_stamp()
            # Priority wave: close/stop, then card, then target/activation,
            # then edits; sequence inside a class by occurrence, so an
            # older notice is never behind a later one merely because a
            # Retry-After deferral pushed its due time past theirs.
            # The first fetch window is only a starting point: when it
            # fills with rows waiting on a deferred blocker, selection
            # comes back short although independent work is due just
            # outside it, and that work would wait sweep after sweep
            # behind rows that cannot send. Keep fetching further due
            # rows (doubling pages, already-fetched rows excluded)
            # until the batch fills or due work is exhausted; waiting
            # rows and their deferral are left exactly as they are.
            deliveries = []
            page_size = max(limit * 4, 100)
            while True:
                query = session.query(PublicationDelivery).filter(
                    PublicationDelivery.status.in_([
                        PublicationDeliveryStatus.PENDING.value,
                        PublicationDeliveryStatus.RETRY.value,
                    ]),
                    PublicationDelivery.next_attempt_at <= now,
                    # Drill rows are never due; excluding them in SQL
                    # keeps a settled drill row from being re-fetched
                    # full-payload every sweep and filling the page.
                    _payload_flag_not_set('ops_drill_row'),
                )
                if deliveries:
                    query = query.filter(PublicationDelivery.id.notin_(
                        [row.id for row in deliveries]))
                page = query.order_by(
                    PublicationDelivery.next_attempt_at.asc(),
                    PublicationDelivery.id.asc(),
                ).limit(page_size).with_for_update(skip_locked=True).all()
                deliveries.extend(
                    row for row in page
                    if not _is_ops_drill_payload(row.payload_json))
                batch = self._due_batch(session, deliveries, now, limit)
                if len(batch) >= limit or len(page) < page_size:
                    break
                page_size *= 2
            work = [(delivery.id, delivery.recommendation_id) for delivery in batch]
            if scan is not None:
                scan.rows_read = pickup_stamp()
            OUTBOX_QUEUE_SIZE.set(len(work))
        return work

    def _load_delivery_entity(self, recommendation_id: int):
        with session_scope() as session:
            rec = self.repo.get(session, recommendation_id)
            return self.repo._to_entity(rec) if rec else None

    async def process_due_once(self, limit: int = _DUE_BATCH_LIMIT, *, isolate_reads: bool = False) -> int:
        # The API worker shares its loop with Native Spot. An outbox scan or
        # projection read waiting on the DB must not park that loop. Delivery
        # remains serial here; do not change claims, sends or idempotency.
        probe = self._pickup_trace
        scan = probe.scan() if probe is not None else None
        kwargs = {'scan': scan} if scan is not None else {}
        work = (await asyncio.to_thread(self._collect_due_work, limit, **kwargs) if isolate_reads
                else self._collect_due_work(limit, **kwargs))
        for delete_id in getattr(self, '_pending_previous_deletes', []) or []:
            await self._delete_previous_live(delete_id)
        self._pending_previous_deletes = []
        for replace_id in getattr(self, '_pending_replacements', []) or []:
            await self._neutralize_replaced_original(replace_id)
        self._pending_replacements = []
        processed = 0
        for index, (delivery_id, recommendation_id) in enumerate(work):
            if index:
                # One delivery's synchronous DB segments run on this
                # loop; yield between deliveries so webhook/health
                # work interleaves instead of waiting out a whole
                # serial batch (live 2027-01-01 slowness). Order,
                # claims and sends are unchanged.
                await asyncio.sleep(0)
            measuring = probe is not None and probe.row_id == delivery_id
            if measuring:
                probe.seen(delivery_id, scan)
                probe.mark(delivery_id, 'entity_load_started')
            try:
                entity = None
                if recommendation_id is not None:
                    entity = (await asyncio.to_thread(self._load_delivery_entity, recommendation_id) if isolate_reads
                              else self._load_delivery_entity(recommendation_id))
                if measuring:
                    probe.mark(delivery_id, 'entity_loaded')
                # Private-only rows (personal trade, no source rec) carry
                # their text in the payload; no entity is needed or invented.
                await self._deliver_one(delivery_id, entity)
                processed += 1
            finally:
                # Report after the normal delivery attempt, so logging cannot delay its claim or send.
                if measuring:
                    try:
                        if sample := probe.result(delivery_id):
                            logger.info('PublicationPickupTrace %s', json.dumps(sample, separators=(',', ':')))
                    except Exception as exc:
                        # Record only the exception type; diagnostic errors cannot change delivery.
                        _log_swallowed(logger, 'publication_outbox:pickup_trace_sink', exc)
        return processed

    async def reconcile_uncertain_once(self, limit: int = 5, *, reader=None) -> list[dict]:
        """Automatic bounded settlement of sealed uncertain sends.

        Evidence-only (see outbox_channel_reader): found records SENT
        without resending, proven absence returns that one row to the
        normal atomic send claim, inconclusive stays sealed with
        backoff.  Runs off-loop; never a mass resend.
        """
        def _run():
            from capitalguard.application.services.outbox_channel_reader import (
                reconcile_uncertain,
            )
            kwargs = {'reader': reader} if reader is not None else {}
            with session_scope() as session:
                verdicts = reconcile_uncertain(session, limit=limit, **kwargs)
                session.commit()
                return verdicts
        return await asyncio.to_thread(_run)

    async def run_worker(self, interval_seconds: float = 15.0) -> None:
        self._stop_event.clear()
        signal = asyncio.Event()
        self._worker_loop, self._due_signal = asyncio.get_running_loop(), signal
        try:
            # Scan on every startup whether or not there was a notification. The interval
            # is only a reconciliation/backoff check for delayed or missed signals.
            can_continue = True
            while not self._stop_event.is_set():
                signal.clear()  # before scanning, so a commit during the scan is not lost
                processed = 0
                resend_allowed = False
                try:
                    processed = await self.process_due_once(isolate_reads=True)
                    loop_now = asyncio.get_running_loop().time()
                    if loop_now >= self._next_uncertain_reconcile_at:
                        self._next_uncertain_reconcile_at = loop_now + 60.0
                        verdicts = await self.reconcile_uncertain_once(limit=5)
                        resend_allowed = any(
                            verdict.get('verdict') == 'resend_allowed'
                            for verdict in verdicts)
                        if verdicts:
                            logger.info(
                                "PublicationOutbox uncertain reconciliation verdicts=%s",
                                [(v.get('delivery_id'), v.get('verdict'))
                                 for v in verdicts])
                except Exception as exc:
                    logger.error("Publication outbox worker iteration failed: error_type=%s", type(exc).__name__)
                if self._stop_event.is_set():
                    break
                if resend_allowed:
                    # Exactly the proven-absent row(s) are PENDING now;
                    # deliver through the normal atomic claim at once.
                    await asyncio.sleep(0)
                    continue
                if can_continue and processed >= _DUE_BATCH_LIMIT:
                    # A full pass can leave work that was already due. Give it one
                    # immediate serial pass; a blocked row must not cause a hot loop.
                    can_continue = False
                    await asyncio.sleep(0)
                    continue
                can_continue = True
                try:
                    await asyncio.wait_for(signal.wait(), timeout=interval_seconds)
                except asyncio.TimeoutError:
                    logger.debug("Publication outbox reconciliation timer elapsed without an insert signal")
        finally:
            self._worker_loop = self._due_signal = None

    async def start(self, interval_seconds: float = 15.0) -> None:
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self.run_worker(interval_seconds))
            logger.info("PublicationOutbox worker started interval_seconds=%s", interval_seconds)

    async def stop(self) -> None:
        self._stop_event.set()
        if self._due_signal is not None:
            self._due_signal.set()
        if self._worker_task:
            await self._worker_task
            self._worker_task = None
            logger.info("PublicationOutbox worker stopped")
