"""Production channel reader feeding outbox reconciliation evidence.

The reconciliation logic (outbox_reconciliation) settles a sealed
uncertain send only from channel evidence.  This module is the
production source of that evidence: it reads the channel through the
existing bounded public-preview reader and matches the exact payload
text the outbox attempted to send.

Honesty rules (section 9): absence is claimed only when the read
completed without failure, was not truncated by its limits, and the
observed posts span the recorded send attempt, so the searched window
provably covers it.  A private channel (no public username), a failed
read, a truncated read, or a window that does not cover the attempt
is inconclusive and stays sealed for manual settlement -- never a
blind resend.  A text match must be unique; two identical posts are
ambiguous evidence, not proof of this delivery.
"""
from __future__ import annotations

import html
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_

from capitalguard.infrastructure.db.models import Channel, PublicationDelivery

from .channel_audit_public_reader import read_public_channel
from .channel_audit_scope import PublicChannelSource
from .outbox_reconciliation import (
    ReconciliationEvidence,
    ReconciliationOutcome,
    is_uncertain,
    reconcile_delivery,
)

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")
# A send accepted by Telegram is stamped by Telegram within seconds of
# the attempt; allow clock skew on both sides when matching by time.
_SKEW = timedelta(minutes=10)


def _normalize(text: str | None) -> str:
    if not text:
        return ""
    return _WS.sub(" ", html.unescape(_TAG.sub(" ", text))).strip()


def _utc(value):
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def channel_evidence(session, row: PublicationDelivery, *,
                     reader=read_public_channel) -> ReconciliationEvidence:
    """Evidence for one sealed row from a real channel read."""
    payload = row.payload_json or {}
    attempt_at = _utc(payload.get("send_attempt_started_at"))
    wanted = _normalize(payload.get("text"))
    channel = session.query(Channel).filter_by(
        telegram_channel_id=row.telegram_channel_id).one_or_none()
    username = (channel.username or "").strip().lstrip("@") if channel else ""
    if not username or attempt_at is None or not wanted:
        return ReconciliationEvidence(
            ReconciliationOutcome.INCONCLUSIVE,
            "channel_reader:unavailable")
    try:
        source = PublicChannelSource.from_input(f"https://t.me/{username}")
    except ValueError:
        return ReconciliationEvidence(
            ReconciliationOutcome.INCONCLUSIVE,
            "channel_reader:unavailable")
    snapshot = reader(source)
    if snapshot.failure is not None or not snapshot.posts:
        return ReconciliationEvidence(
            ReconciliationOutcome.INCONCLUSIVE,
            f"channel_reader:{snapshot.failure or 'empty'}")
    # The match window is anchored to the send attempt, never to the
    # read time: a later identical post (e.g. a re-publication long
    # after this attempt) must not settle this sealed row as sent and
    # thereby suppress its one safe resend.
    matches = [
        post for post in snapshot.posts
        if _normalize(post.raw_text) == wanted
        and post.published_at is not None
        and attempt_at - _SKEW <= post.published_at <= attempt_at + _SKEW
    ]
    if len(matches) == 1:
        return ReconciliationEvidence(
            ReconciliationOutcome.FOUND, "channel_reader:public_preview",
            message_id=matches[0].message_id)
    if len(matches) > 1:
        return ReconciliationEvidence(
            ReconciliationOutcome.INCONCLUSIVE,
            "channel_reader:ambiguous_match")
    # Absence proof: complete read, not truncated, and observed posts
    # span the attempt (an older post exists and the read is later),
    # so a post sent at attempt time would have been in the window.
    stamps = [p.published_at for p in snapshot.posts if p.published_at]
    if (not snapshot.limit_reached and stamps
            and min(stamps) <= attempt_at <= snapshot.read_at):
        return ReconciliationEvidence(
            ReconciliationOutcome.ABSENT, "channel_reader:public_preview",
            searched_from=min(stamps), searched_until=snapshot.read_at)
    return ReconciliationEvidence(
        ReconciliationOutcome.INCONCLUSIVE,
        "channel_reader:window_unproven")


def reconcile_uncertain(session, *, limit: int = 5,
                        reader=read_public_channel, now=None,
                        force: bool = False) -> list[dict]:
    """Settle a bounded batch of sealed uncertain rows from evidence.

    Safe to run automatically: each row is claimed atomically by
    moving ``next_attempt_at`` to a short lease (only the claim winner
    reads/settles it), inconclusive rows back off 15m->60m instead of
    being re-read every worker pass, a unique found post records SENT
    with no resend, and only proven absence returns exactly that one
    row to PENDING for the normal atomic send claim.  No mass resend:
    ``limit`` bounds every pass and absence is never inferred from a
    failed/truncated/private read.  ``force`` is the owner command:
    it may claim a backed-off row early, never a row under an active
    lease.  The caller owns the transaction.
    """
    from .outbox_reconciliation import UNCONFIRMED_CODES
    from capitalguard.infrastructure.db.models import (
        PublicationDeliveryStatus,
    )
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    query = session.query(PublicationDelivery.id).filter(
        PublicationDelivery.status == PublicationDeliveryStatus.FAILED.value,
        PublicationDelivery.last_error.in_(sorted(UNCONFIRMED_CODES)),
    )
    if not force:
        query = query.filter(or_(
            PublicationDelivery.next_attempt_at.is_(None),
            PublicationDelivery.next_attempt_at <= now))
    candidate_ids = [row_id for (row_id,) in query.order_by(
        PublicationDelivery.id.asc()).limit(max(1, limit)).all()]
    verdicts = []
    for row_id in candidate_ids:
        claim_until = now + timedelta(minutes=2)
        claimable = [or_(
            PublicationDelivery.next_attempt_at.is_(None),
            PublicationDelivery.next_attempt_at <= now)]
        if force:
            # Backoff is >=15m; a lease is 2m.  Owner force may take a
            # backed-off row, but not one another reconciler claimed
            # within its lease window.
            claimable = [or_(
                PublicationDelivery.next_attempt_at.is_(None),
                PublicationDelivery.next_attempt_at <= now,
                PublicationDelivery.next_attempt_at
                > now + timedelta(minutes=2))]
        claimed = session.query(PublicationDelivery).filter(
            PublicationDelivery.id == row_id,
            PublicationDelivery.status
            == PublicationDeliveryStatus.FAILED.value,
            PublicationDelivery.last_error.in_(sorted(UNCONFIRMED_CODES)),
            *claimable,
        ).update({PublicationDelivery.next_attempt_at: claim_until},
                 synchronize_session=False)
        if claimed != 1:
            continue
        session.expire_all()
        row = session.query(PublicationDelivery).filter_by(id=row_id).one()
        if not is_uncertain(row):
            continue
        evidence = channel_evidence(session, row, reader=reader)
        verdict = reconcile_delivery(session, row, evidence, now=now)
        if verdict == "inconclusive":
            history = len((row.payload_json or {}).get(
                "reconciliation_history") or [])
            delay = min(60, 15 * 2 ** min(max(history - 1, 0), 2))
            row.next_attempt_at = now + timedelta(minutes=delay)
        session.flush()
        verdicts.append({
            "delivery_id": row.id,
            "operation": row.operation,
            "verdict": verdict,
            "evidence_source": evidence.source,
            "message_id": evidence.message_id,
        })
    return verdicts
