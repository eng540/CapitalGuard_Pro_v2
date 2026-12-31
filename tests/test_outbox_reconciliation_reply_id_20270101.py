"""Settled REPLY/CLOSE notices join the one-live-event rule.

Reviewer hold 20045 on c70889cb: settling an uncertain REPLY/CLOSE
send (channel reconciliation FOUND, or owner confirmed_sent) recorded
the message id only in the scalar telegram_message_id column, while
predecessor recognition reads payload_json.telegram_reply_message_id
alone — so a settled scalar notice stayed standing beside its
successor.  Both settlement paths must fill the payload field, for
both channel-notice operations, and the settled notice must then be
deleted when the newer live notice succeeds.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import publication_outbox_service as pub
from capitalguard.application.services.outbox_reconciliation import (
    ReconciliationEvidence,
    ReconciliationOutcome,
    manual_settle,
    reconcile_delivery,
)
from capitalguard.application.services.publication_outbox_service import (
    PublicationOutboxService,
)
from capitalguard.infrastructure.db.models import (
    PublicationDeliveryStatus,
    User,
)
from capitalguard.infrastructure.db.repository import RecommendationRepository
from tests.test_publication_outbox import _recommendation

CHANNEL = -100777
CARD_ID = 501
SETTLED_ID = 590


@contextmanager
def _scope(session):
    yield session


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["REPLY", "CLOSE"])
@pytest.mark.parametrize("settlement", ["found", "confirmed_sent"])
async def test_settled_notice_deleted_when_newer_succeeds(
        db_session, monkeypatch, operation, settlement):
    monkeypatch.setattr(pub, "session_scope", lambda: _scope(db_session))
    analyst = User(telegram_user_id=555001, is_active=True)
    db_session.add(analyst)
    db_session.flush()
    rec = _recommendation(db_session)
    rec.analyst_id = analyst.id
    db_session.flush()

    notifier = MagicMock()
    notifier.bot_username = "TestBot"
    notifier.post_to_channel = AsyncMock(return_value=(CHANNEL, CARD_ID))
    notifier.post_notification_reply = AsyncMock(return_value=601)
    notifier.delete_channel_message = AsyncMock(return_value=True)
    notifier.send_private_text = AsyncMock(
        side_effect=lambda chat_id, text: (chat_id, 701))
    repo = RecommendationRepository()
    outbox = PublicationOutboxService(repo, notifier)
    entity = repo._to_entity(rec)

    create, = outbox.enqueue_create_deliveries(db_session, rec.id, [CHANNEL])
    db_session.commit()
    assert (await outbox._deliver_one(create.id, entity))["bucket"] == "success"

    # The notice Telegram accepted but whose acceptance was never
    # recorded: sealed FAILED with an unconfirmed code.
    settled, = outbox.enqueue_operation(
        db_session, rec.id, [CHANNEL], operation, "event:settled",
        payload={"text": "✅ #ETHUSDT SHORT — حدث مسوّى"})
    settled.status = PublicationDeliveryStatus.FAILED.value
    settled.attempts = 1
    settled.last_error = "LIVE_LIFECYCLE_REPLY_UNCONFIRMED"
    settled.payload_json = {
        **(settled.payload_json or {}),
        "send_attempt_started_at": datetime.now(timezone.utc).isoformat(),
    }
    db_session.commit()
    assert "telegram_reply_message_id" not in settled.payload_json

    now = datetime.now(timezone.utc)
    if settlement == "found":
        verdict = reconcile_delivery(
            db_session, settled, ReconciliationEvidence(
                outcome=ReconciliationOutcome.FOUND,
                message_id=SETTLED_ID, source="channel_history"), now=now)
        assert settled.payload_json["reconciliation_history"][-1][
            "message_id"] == SETTLED_ID
    else:
        verdict = manual_settle(
            db_session, settled, decision="confirmed_sent",
            actor="owner:99", message_id=SETTLED_ID, now=now)
        assert settled.payload_json["manual_settlement"][
            "decision"] == "confirmed_sent"
    db_session.commit()
    assert verdict == "sent_recorded"
    assert settled.status == PublicationDeliveryStatus.SENT.value
    # The field predecessor recognition actually reads.
    assert settled.payload_json["telegram_reply_message_id"] == SETTLED_ID

    newer, = outbox.enqueue_operation(
        db_session, rec.id, [CHANNEL], "REPLY", "event:newer",
        payload={"text": "🏆 #ETHUSDT SHORT — حدث أحدث"})
    db_session.commit()
    assert newer.payload_json["previous_live_message_id"] == SETTLED_ID
    assert (await outbox._deliver_one(newer.id, entity))["bucket"] == "success"
    notifier.delete_channel_message.assert_awaited_once_with(
        CHANNEL, SETTLED_ID)
    assert newer.payload_json["previous_live_outcome"] == "deleted"
