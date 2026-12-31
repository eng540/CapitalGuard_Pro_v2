"""Uncertain Telegram send reconciliation (blueprint 3.6, section 9).

A crash after Telegram accepted a message but before the acceptance was
recorded leaves the delivery sealed FAILED with an unconfirmed code: no
path resends it.  This module is the only way out of that seal:

- channel reconciliation proves the message exists -> record SENT and
  its binding, never resend;
- channel reconciliation proves absence over a searched window that
  covers the recorded send attempt -> exactly one resend is allowed;
- anything else is inconclusive and stays sealed for manual settlement
  by the owner (confirmed sent / resend / abandon), recorded with actor.

The financial effect and its event were committed with the outbox row in
one transaction before any send; reconciliation never touches them, so
the effect cannot duplicate in any outcome.  Exactly-once external
delivery is not claimed: without a proven channel reader the honest
state is inconclusive plus manual settlement, never a blind resend.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

from capitalguard.infrastructure.db.models import (
    PublicationDelivery,
    PublicationDeliveryStatus,
    PublishedMessage,
)

# Terminal codes meaning Telegram may already hold the message.  Kept in
# step with publication_outbox_service.UNCONFIRMED_CODES; duplicated here
# so this module never imports the outbox service (no cycle).
UNCONFIRMED_CODES = frozenset({
    "LIVE_LIFECYCLE_REPLY_UNCONFIRMED", "POST_EDIT_ALERT_UNCONFIRMED",
    "POST_ABSENCE_ALERT_UNCONFIRMED", "CREATE_SEND_UNCONFIRMED",
    "REPLACE_SEND_UNCONFIRMED", "PRIVATE_SEND_UNCONFIRMED",
    "TELEGRAM_SEND_UNCONFIRMED", "ORDERED_SPOT_SEND_UNCONFIRMED",
})


class ReconciliationOutcome(str, Enum):
    FOUND = "found"
    ABSENT = "absent"
    INCONCLUSIVE = "inconclusive"


@dataclass(frozen=True)
class ReconciliationEvidence:
    outcome: ReconciliationOutcome
    source: str
    message_id: int | None = None
    searched_from: datetime | None = None
    searched_until: datetime | None = None


def is_uncertain(row: PublicationDelivery) -> bool:
    return (row.status == PublicationDeliveryStatus.FAILED.value
            and row.last_error in UNCONFIRMED_CODES)


def _utc(value):
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _record(row: PublicationDelivery, entry: dict) -> None:
    payload = dict(row.payload_json or {})
    history = list(payload.get("reconciliation_history") or [])
    history.append(entry)
    payload["reconciliation_history"] = history
    row.payload_json = payload


def _record_sent(session, row: PublicationDelivery, message_id: int, now: datetime) -> None:
    row.status = PublicationDeliveryStatus.SENT.value
    row.telegram_message_id = message_id
    row.sent_at = row.sent_at or now
    row.last_error = None
    if row.operation in ("REPLY", "CLOSE"):
        # Predecessor recognition for the one-live-event rule reads
        # only payload_json.telegram_reply_message_id (the same field
        # the normal send and stale-lease recovery paths record), so
        # a settled channel notice must carry its message id there
        # too; the scalar column alone left it standing beside its
        # successor.  Merge, never replace: reconciliation_history /
        # manual_settlement already recorded in the payload stand.
        row.payload_json = {**(row.payload_json or {}),
                            "telegram_reply_message_id": message_id}
    if row.operation in ("CREATE", "REPLACE") and row.recommendation_id:
        published = session.query(PublishedMessage).filter_by(
            recommendation_id=row.recommendation_id,
            telegram_channel_id=row.telegram_channel_id).one_or_none()
        if published is None:
            session.add(PublishedMessage(
                recommendation_id=row.recommendation_id,
                telegram_channel_id=row.telegram_channel_id,
                telegram_message_id=message_id))
        else:
            published.telegram_message_id = message_id


def reconcile_delivery(session, row: PublicationDelivery, evidence: ReconciliationEvidence,
                       *, now: datetime | None = None) -> str:
    """Settle one sealed uncertain delivery from channel evidence.

    Returns sent_recorded / resend_allowed / inconclusive / not_uncertain.
    The caller owns the transaction.
    """
    now = now or datetime.now(timezone.utc)
    if not is_uncertain(row):
        return "not_uncertain"
    entry = {"at": now.isoformat(), "source": evidence.source,
             "outcome": evidence.outcome.value}
    if evidence.outcome is ReconciliationOutcome.FOUND:
        if type(evidence.message_id) is not int or evidence.message_id <= 0:
            entry["outcome"] = "inconclusive"
            _record(row, entry)
            return "inconclusive"
        entry["message_id"] = evidence.message_id
        _record(row, entry)
        _record_sent(session, row, evidence.message_id, now)
        return "sent_recorded"
    if evidence.outcome is ReconciliationOutcome.ABSENT:
        attempt_at = _utc((row.payload_json or {}).get("send_attempt_started_at"))
        searched_from = _utc(evidence.searched_from)
        searched_until = _utc(evidence.searched_until)
        # Absence is proof only over a window covering the recorded send
        # attempt; a partial search or an unstamped attempt proves nothing.
        if (attempt_at is None or searched_from is None
                or searched_until is None
                or searched_from > attempt_at or searched_until < attempt_at):
            entry["outcome"] = "inconclusive"
            _record(row, entry)
            return "inconclusive"
        entry["searched_from"] = searched_from.isoformat()
        entry["searched_until"] = searched_until.isoformat()
        _record(row, entry)
        # Proven absent is a confirmed-not-sent verdict: the delivery
        # path must not reseal this row as uncertain on its next claim.
        payload = dict(row.payload_json or {})
        payload["retryable_confirmed"] = True
        row.payload_json = payload
        row.status = PublicationDeliveryStatus.PENDING.value
        row.last_error = None
        row.next_attempt_at = now
        return "resend_allowed"
    _record(row, entry)
    return "inconclusive"


def manual_settle(session, row: PublicationDelivery, *, decision: str, actor: str,
                  message_id: int | None = None,
                  now: datetime | None = None) -> str:
    """Owner settlement when channel reconciliation is impossible.

    decision: confirmed_sent (message_id required) / resend / abandon.
    Recorded with actor and time; never automatic.
    """
    now = now or datetime.now(timezone.utc)
    if not is_uncertain(row):
        return "not_uncertain"
    if decision not in ("confirmed_sent", "resend", "abandon"):
        raise ValueError(f"unknown manual settlement decision: {decision}")
    if decision == "confirmed_sent" and (
            type(message_id) is not int or message_id <= 0):
        raise ValueError("confirmed_sent requires the channel message_id")
    payload = dict(row.payload_json or {})
    payload["manual_settlement"] = {
        "decision": decision, "actor": actor, "at": now.isoformat(),
        "message_id": message_id,
    }
    row.payload_json = payload
    if decision == "confirmed_sent":
        _record_sent(session, row, message_id, now)
        return "sent_recorded"
    if decision == "resend":
        payload = dict(row.payload_json or {})
        payload["retryable_confirmed"] = True
        row.payload_json = payload
        row.status = PublicationDeliveryStatus.PENDING.value
        row.last_error = None
        row.next_attempt_at = now
        return "resend_allowed"
    row.last_error = "MANUAL_SETTLEMENT_ABANDONED"
    return "abandoned"


def uncertain_deliveries(session, *, limit: int = 50) -> list[dict]:
    """Owner face: sealed uncertain deliveries awaiting reconciliation."""
    rows = session.query(PublicationDelivery).filter(
        PublicationDelivery.status == PublicationDeliveryStatus.FAILED.value,
        PublicationDelivery.last_error.in_(sorted(UNCONFIRMED_CODES)),
    ).order_by(PublicationDelivery.id.asc()).limit(limit).all()
    return [{
        "delivery_id": row.id,
        "recommendation_id": row.recommendation_id,
        "channel_id": row.telegram_channel_id,
        "operation": row.operation,
        "code": row.last_error,
        "attempts": row.attempts,
        "send_attempt_started_at": (row.payload_json or {}).get(
            "send_attempt_started_at"),
        "reconciliations": len(
            (row.payload_json or {}).get("reconciliation_history") or []),
    } for row in rows]
