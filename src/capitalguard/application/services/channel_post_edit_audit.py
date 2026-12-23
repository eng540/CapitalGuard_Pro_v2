"""Evidence for delivered recommendation posts, not Telegram deletion or editor detection."""
from contextvars import ContextVar
from datetime import datetime, timezone
from hashlib import sha256
from html import escape
import logging
import re

from capitalguard.config import settings
from capitalguard.infrastructure.db.models import Channel, PublicationDelivery, PublishedMessage, Recommendation, User

log = logging.getLogger(__name__)
ALERT = "POST_EDIT_ALERT"
ABSENCE_ALERT = "POST_ABSENT"
_STATE = "channel_post_edit_evidence"
# The PTB notifier provides actual Message acknowledgements without changing notifier return contracts.
telegram_ack: ContextVar[list | None] = ContextVar("channel_post_edit_ack", default=None)


def capture_message(message):
    collector = telegram_ack.get()
    if collector is None:
        return
    text = getattr(message, "text", None)
    if text is None:
        text = getattr(message, "caption", None)
    timestamp = getattr(message, "edit_date", None) or getattr(message, "date", None)
    channel_id = getattr(getattr(message, "chat", None), "id", None)
    message_id = getattr(message, "message_id", None)
    if type(channel_id) is int and type(message_id) is int and isinstance(text, str) and isinstance(timestamp, datetime):
        collector.append((channel_id, message_id, int(timestamp.timestamp()), text))


def _digest(text):
    return sha256(" ".join(text.split()).encode()).hexdigest()


def _state(delivery):
    return dict((delivery.payload_json or {}).get(_STATE) or {})


def _write_state(delivery, state):
    delivery.payload_json = {**(delivery.payload_json or {}), _STATE: state}


def _locked_create(session, rec_id, channel_id, message_id):
    rows = session.query(PublicationDelivery).filter_by(
        recommendation_id=rec_id, telegram_channel_id=channel_id, telegram_message_id=message_id,
        operation="CREATE", status="SENT",
    ).filter(PublicationDelivery.sent_at.isnot(None)).with_for_update().all()
    return rows[0] if len(rows) == 1 else None


def _snippet(text):
    # Bounded quoted evidence, not Telegram markup. Build at most two excerpts under the message limit.
    return escape(text[:800] + ("… [مقتطف]" if len(text) > 800 else ""))


def _private_post_recipients(session, rec_id, channel_id):
    owner = session.query(User).join(Recommendation, Recommendation.analyst_id == User.id).join(
        Channel, (Channel.analyst_id == User.id) & (Channel.telegram_channel_id == channel_id)
    ).filter(Recommendation.id == rec_id, Channel.is_active.is_(True)).one_or_none()
    if owner is None or not owner.is_active or type(owner.telegram_user_id) is not int or owner.telegram_user_id <= 0:
        return set()
    recipients = {owner.telegram_user_id}
    admin = str(settings.TELEGRAM_ADMIN_CHAT_ID or "").strip()
    if re.fullmatch(r"[1-9][0-9]{0,15}", admin):
        recipients.add(int(admin))
    return recipients


def record_unavailable_reply_anchor(session, outbox, delivery, *, channel_id, message_id, create_id, observed_at):
    """Record only an explicit provider rejection on a still-bound, dated CREATE."""
    if not re.fullmatch(r"-100[1-9][0-9]*", str(channel_id)):
        return
    original = _locked_create(session, delivery.recommendation_id, channel_id, message_id)
    if original is None or original.id != create_id or outbox._original_live_post(
        session, delivery.recommendation_id, channel_id,
    ) != (create_id, message_id):
        return
    recipients = _private_post_recipients(session, delivery.recommendation_id, channel_id)
    if not recipients:
        return
    key = f"post-unavailable:{channel_id}:{message_id}"
    if session.query(PublicationDelivery.id).filter_by(recommendation_id=delivery.recommendation_id, operation=ABSENCE_ALERT).filter(
        PublicationDelivery.idempotency_key.endswith(f":event:{key}")
    ).first():
        return
    when = observed_at.strftime("%Y-%m-%d %H:%M:%S UTC")
    link = f"https://t.me/c/{str(channel_id)[4:]}/{message_id}"
    text = ("تعذّر الوصول إلى منشور التوصية عند الرد عليه.\n"
            "الأساس: تيليجرام أفاد بأن المنشور الأصلي لم يُعثر عليه عند محاولة الرد على الرسالة المسجلة. لا يثبت ذلك حذف المنشور.\n"
            f"الوقت: {when}\n<a href=\"{link}\">رابط المنشور المسجل</a>")
    evidence = {"basis": "TELEGRAM_REPLY_ORIGINAL_NOT_FOUND", "channel_id": str(channel_id),
                "message_id": str(message_id), "observed_at": observed_at.isoformat()}
    outbox.enqueue_operation(session, delivery.recommendation_id, recipients, ABSENCE_ALERT, key,
                             {"text": text, "post_unavailable_evidence": evidence})
    # Repair: a replacement card bound to the same logical identity, with
    # a repost notice replying to the new card (outputs-C tamper branch).
    # The absence evidence above never claims an external deletion.
    enqueue_replacement = getattr(outbox, "_enqueue_replacement", None)
    if callable(enqueue_replacement):
        enqueue_replacement(session, delivery, reason="card_unavailable", announce=True)


def _notify(session, outbox, delivery, observed, state):
    timestamp, text = observed
    digest = _digest(text)
    baseline = state.get("system_text")
    if timestamp < max(state.get("system_time", 0), state.get("observed_time", 0)):
        return "STALE"
    if digest == state.get("observed_hash"):
        state["observed_time"] = timestamp
        return "UNCHANGED"
    event_key = f"post-edit:{delivery.telegram_channel_id}:{delivery.telegram_message_id}:"
    event_key += f"{timestamp}:{digest}" if isinstance(baseline, str) else "no-baseline"
    if session.query(PublicationDelivery.id).filter_by(recommendation_id=delivery.recommendation_id, operation=ALERT).filter(
        PublicationDelivery.idempotency_key.endswith(f":event:{event_key}")
    ).first():
        return "REDELIVERY"
    state.update(observed_hash=digest, observed_time=timestamp)
    if isinstance(baseline, str) and digest == _digest(baseline):
        return "SYSTEM_OR_UNCHANGED"

    recipients = _private_post_recipients(session, delivery.recommendation_id, delivery.telegram_channel_id)
    if not recipients:
        return "NO_PRIVATE_RECIPIENT"
    chat = str(delivery.telegram_channel_id)
    link = f"https://t.me/c/{chat[4:]}/{delivery.telegram_message_id}"
    when = datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    suffix = f"\nالوقت: {when}\n<a href=\"{link}\">رابط رسالة القناة</a>"
    if isinstance(baseline, str):
        content = f"تنبيه: تغيّر نص توصية منشورة.\nقبل (آخر نص أقرّه النظام):\n<pre>{_snippet(baseline)}</pre>\nبعد:\n<pre>{_snippet(text)}</pre>"
        outcome = "MATERIAL_EDIT"
    else:
        content = "تنبيه: رُصد تعديل على رسالة توصية منشورة. لا خط أساس محفوظ؛ لا يمكن عرض قبل/بعد."
        outcome = "NO_BASELINE"
    outbox.enqueue_operation(session, delivery.recommendation_id, recipients, ALERT, event_key, {"text": content + suffix})
    # Repair the card from the record and tell channel followers with a
    # short record phrase carrying no old numbers (outputs-C). The repair
    # edit's acknowledgement re-baselines the system text.
    outbox.enqueue_operation(session, delivery.recommendation_id,
                             [delivery.telegram_channel_id], "UPDATE",
                             f"tamper-repair:{event_key}")
    if outcome == "MATERIAL_EDIT":
        from capitalguard.interfaces.formatting.channel_lifecycle import event_line
        identity = session.query(Recommendation.asset, Recommendation.side).filter(
            Recommendation.id == delivery.recommendation_id).one_or_none()
        asset, side = identity if identity else (None, None)
        outbox.enqueue_operation(
            session, delivery.recommendation_id, [delivery.telegram_channel_id],
            "REPLY", f"tamper-notice:{event_key}",
            {"text": event_line("⚠️", asset, side,
                                "عُدّل منشور التوصية خارج النظام · أُعيدت البطاقة من السجل")})
    return outcome


def observe_edit(session, outbox, *, channel_id, message_id, timestamp, text):
    """Call only from authenticated Telegram edited-channel-post dispatch, never from user-input routes."""
    if not re.fullmatch(r"-100[1-9][0-9]*", str(channel_id)) or not isinstance(text, str):
        return "UNSUPPORTED"
    owned = session.query(Channel.id).filter_by(telegram_channel_id=channel_id, is_active=True).first()
    if owned is None:
        return "UNLINKED_CHANNEL"
    matches = session.query(PublishedMessage).filter_by(telegram_channel_id=channel_id, telegram_message_id=message_id).with_for_update().all()
    if len(matches) != 1:
        log.info("Channel edit diagnostic: UNKNOWN_OR_AMBIGUOUS_POST")
        return "UNKNOWN_POST"
    sent_creates = session.query(PublicationDelivery).filter_by(
        recommendation_id=matches[0].recommendation_id, telegram_channel_id=channel_id,
        operation="CREATE", status="SENT",
    ).order_by(PublicationDelivery.id).limit(2).with_for_update().all()
    if len(sent_creates) > 1 or (sent_creates and sent_creates[0].telegram_message_id != message_id):
        log.info("Channel edit diagnostic: AMBIGUOUS_SENT_CREATE")
        return "AMBIGUOUS_SENT_CREATE"
    if not sent_creates or sent_creates[0].sent_at is None:
        # Legacy saved Telegram IDs may lack a dated Outbox receipt. Do not reconstruct text.
        log.info("Channel edit diagnostic: NO_SENT_CREATE_BASELINE")
        return _notify(session, outbox, matches[0], (timestamp, text), {})
    delivery = sent_creates[0]
    state = _state(delivery)
    processing_update = session.query(PublicationDelivery.id).filter_by(
        recommendation_id=delivery.recommendation_id, telegram_channel_id=channel_id,
        operation="UPDATE", status="PROCESSING",
    ).first()
    if processing_update:
        # Telegram can deliver the bot's own edit event before its API acknowledgement.
        # Carry it by the locked CREATE row until the UPDATE worker records the acknowledgement.
        pending = list(state.get("pending_edits", []))
        candidate = [timestamp, text]
        if candidate not in pending:
            pending.append(candidate)
            if len(pending) > 32:  # bound transient evidence in the outbox, with a visible operator flag
                log.warning("Channel edit diagnostic: PENDING_EVIDENCE_LIMIT")
                pending = pending[-32:]
            state["pending_edits"] = pending
            _write_state(delivery, state)
        return "AWAITING_SYSTEM_ACK"
    result = _notify(session, outbox, delivery, (timestamp, text), state)
    _write_state(delivery, state)
    return result


def settle_system_post(session, outbox, delivery, *, acknowledgements=(), message_id=None):
    """Refresh the last exact text and settle racing edits inside the existing delivery transaction."""
    if delivery.operation not in {"CREATE", "UPDATE", "REPLACE"}:
        return
    if delivery.operation in {"CREATE", "REPLACE"}:
        original = delivery
    elif message_id:
        original = _locked_create(session, delivery.recommendation_id, delivery.telegram_channel_id, message_id)
    else:
        bound = session.query(PublishedMessage).filter_by(
            recommendation_id=delivery.recommendation_id, telegram_channel_id=delivery.telegram_channel_id,
        ).all()
        original = _locked_create(session, delivery.recommendation_id, delivery.telegram_channel_id,
                                  bound[0].telegram_message_id) if len(bound) == 1 else None
    if original is None:
        return
    state = _state(original)
    acks = list(state.pop("pending_system_acks", []))
    for entry in acknowledgements:
        if entry[:2] == (original.telegram_channel_id, original.telegram_message_id):
            acks.append([entry[2], entry[3]])
    if delivery.operation == "UPDATE" and session.query(PublicationDelivery.id).filter_by(
        recommendation_id=delivery.recommendation_id, telegram_channel_id=delivery.telegram_channel_id,
        operation="UPDATE", status="PROCESSING",
    ).filter(PublicationDelivery.id != delivery.id).first():
        if acks:
            state["pending_system_acks"] = acks
            _write_state(original, state)
        return
    system_events = {(stamp, _digest(text)) for stamp, text in acks}
    pending = [event for event in sorted(state.pop("pending_edits", []), key=lambda event: event[0])
               if (event[0], _digest(event[1])) not in system_events]
    for stamp, text in sorted(acks, key=lambda entry: entry[0]):
        if stamp < state.get("system_time", 0):
            continue
        while pending and pending[0][0] < stamp:
            _notify(session, outbox, original, pending.pop(0), state)
        state.update(system_time=stamp, system_text=text)
        if stamp >= state.get("observed_time", 0):
            state.update(observed_time=stamp, observed_hash=_digest(text))
    for observation in pending:
        _notify(session, outbox, original, observation, state)
    if state:
        _write_state(original, state)
