"""Production channel reader + owner surface for uncertain sends.

Success, proven absence, ambiguity, and private-channel inconclusive
all settle through the existing evidence rules; no blind resend.
"""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from capitalguard.application.services.channel_audit_public_reader import (
    PublicChannelSnapshot,
    PublicPostSnapshot,
)
from capitalguard.application.services.channel_audit_scope import (
    PublicChannelSource,
)
from capitalguard.application.services.outbox_channel_reader import (
    channel_evidence,
    reconcile_uncertain,
)
from capitalguard.application.services.outbox_reconciliation import (
    ReconciliationOutcome,
)
from capitalguard.infrastructure.db.models import (
    Channel,
    PublicationDelivery,
    PublicationDeliveryStatus,
)

ATTEMPT = datetime.now(timezone.utc) - timedelta(hours=1)
TEXT = "🛡 BTCUSDT LONG\nEntry 50000"


def _row(session, *, username="cgchan"):
    session.add(Channel(analyst_id=1, telegram_channel_id=-1001,
                        username=username, title="CG"))
    row = PublicationDelivery(
        recommendation_id=None, telegram_channel_id=-1001,
        operation="CREATE", status=PublicationDeliveryStatus.FAILED.value,
        idempotency_key=f"k-{username}-{id(session)}-{len(session.new)}",
        attempts=1, last_error="CREATE_SEND_UNCONFIRMED",
        payload_json={"text": TEXT,
                      "send_attempt_started_at": ATTEMPT.isoformat()})
    session.add(row)
    session.flush()
    return row


def _reader(posts, *, failure=None, limit=False):
    def read(source):
        return PublicChannelSnapshot(
            source, ATTEMPT + timedelta(minutes=30), tuple(posts),
            1, limit, failure)
    return read


def _post(mid, text, when):
    return PublicPostSnapshot(mid, when, text, False, False)


def test_found_unique_match_records_sent(db_session):
    row = _row(db_session)
    reader = _reader([
        _post(10, "older", ATTEMPT - timedelta(hours=2)),
        _post(11, TEXT, ATTEMPT + timedelta(seconds=5))])
    verdicts = reconcile_uncertain(db_session, reader=reader)
    assert verdicts[0]["verdict"] == "sent_recorded"
    assert row.status == PublicationDeliveryStatus.SENT.value
    assert row.telegram_message_id == 11


def test_later_matching_post_never_settles_old_row_as_sent(db_session):
    # Regression (reviewer 19682): the only identical post is well
    # after the attempt window (attempt + 25m > attempt + _SKEW) yet
    # inside the old read-anchored ceiling (read_at + _SKEW).  It must
    # not settle this sealed row as sent_recorded; with no older post
    # proving the window spans the attempt, the row stays sealed.
    row = _row(db_session)
    reader = _reader([_post(11, TEXT, ATTEMPT + timedelta(minutes=25))])
    verdicts = reconcile_uncertain(db_session, reader=reader)
    assert verdicts[0]["verdict"] == "inconclusive"
    assert row.status == PublicationDeliveryStatus.FAILED.value
    assert row.telegram_message_id is None


def test_proven_absence_allows_one_resend(db_session):
    row = _row(db_session)
    reader = _reader([
        _post(10, "older", ATTEMPT - timedelta(hours=2)),
        _post(11, "newer other", ATTEMPT + timedelta(minutes=5))])
    verdicts = reconcile_uncertain(db_session, reader=reader)
    assert verdicts[0]["verdict"] == "resend_allowed"
    assert row.status == PublicationDeliveryStatus.PENDING.value
    assert row.payload_json["retryable_confirmed"] is True


def test_ambiguous_duplicate_text_stays_sealed(db_session):
    row = _row(db_session)
    reader = _reader([
        _post(11, TEXT, ATTEMPT + timedelta(seconds=5)),
        _post(12, TEXT, ATTEMPT + timedelta(minutes=3))])
    verdicts = reconcile_uncertain(db_session, reader=reader)
    assert verdicts[0]["verdict"] == "inconclusive"
    assert row.status == PublicationDeliveryStatus.FAILED.value


def test_private_channel_and_failed_read_are_inconclusive(db_session):
    row = _row(db_session, username=None)
    ev = channel_evidence(db_session, row, reader=_reader([]))
    assert ev.outcome is ReconciliationOutcome.INCONCLUSIVE
    # Failed read on a public channel is likewise inconclusive.
    db_session.query(Channel).update({Channel.username: "cgchan"})
    db_session.flush()
    ev2 = channel_evidence(
        db_session, row, reader=_reader([], failure="SOURCE_UNAVAILABLE"))
    assert ev2.outcome is ReconciliationOutcome.INCONCLUSIVE
    assert row.status == PublicationDeliveryStatus.FAILED.value


def test_truncated_read_never_proves_absence(db_session):
    row = _row(db_session)
    reader = _reader(
        [_post(10, "older", ATTEMPT - timedelta(hours=2))], limit=True)
    verdicts = reconcile_uncertain(db_session, reader=reader)
    assert verdicts[0]["verdict"] == "inconclusive"
    assert row.status == PublicationDeliveryStatus.FAILED.value


def test_owner_surface_list_and_manual_settle(db_session, monkeypatch):
    from capitalguard.infrastructure.db import uow
    from capitalguard.interfaces.telegram import admin_commands

    row = _row(db_session)
    db_session.commit()
    monkeypatch.setattr(admin_commands, "_is_admin", lambda _: True)

    @contextmanager
    def _scope():
        yield db_session

    monkeypatch.setattr(uow, "session_scope", _scope)
    reply = AsyncMock()
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=99, type="private"),
        message=SimpleNamespace(reply_text=reply))
    asyncio.run(admin_commands.outbox_uncertain_cmd(
        update, SimpleNamespace(args=[])))
    assert f"#{row.id}" in reply.await_args.args[0]
    reply.reset_mock()
    asyncio.run(admin_commands.outbox_settle_cmd(
        update, SimpleNamespace(args=[str(row.id), "resend"])))
    assert "إعادة إرسال واحدة" in reply.await_args.args[0]
    db_session.expire_all()
    settled = db_session.query(PublicationDelivery).filter_by(
        id=row.id).one()
    assert settled.status == PublicationDeliveryStatus.PENDING.value
    assert settled.payload_json["manual_settlement"]["actor"] == "owner:99"
