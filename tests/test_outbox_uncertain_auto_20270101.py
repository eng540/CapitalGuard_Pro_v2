"""Acceptance: real CREATE path -> uncertain -> automatic settlement.

The CREATE row is enqueued exactly as production creation does (no
payload text; the card renders at send time through the real
TelegramNotifier), transport times out after contact, and automatic
reconciliation settles from channel evidence with no second send.
Only the Telegram transport and channel read are fakes.
"""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.error import TimedOut

from capitalguard.application.services import publication_outbox_service as pub
from capitalguard.application.services.channel_audit_public_reader import (
    PublicChannelSnapshot, PublicPostSnapshot)
from capitalguard.application.services.outbox_channel_reader import (
    reconcile_uncertain)
from capitalguard.application.services.publication_outbox_service import (
    PublicationOutboxService)
from capitalguard.infrastructure.db.models import (
    Channel, PublicationDelivery, PublishedMessage, User)
from capitalguard.infrastructure.db.repository import RecommendationRepository
from capitalguard.infrastructure.notify.telegram import TelegramNotifier
from tests.test_publication_outbox import _recommendation

CHANNEL = -100777


@contextmanager
def _scope(session):
    yield session


@pytest.fixture
def scene(db_session, monkeypatch):
    monkeypatch.setattr(pub, "session_scope", lambda: _scope(db_session))
    analyst = User(telegram_user_id=555001, is_active=True)
    db_session.add(analyst)
    db_session.add(Channel(analyst_id=1, telegram_channel_id=CHANNEL,
                           username="cgchan", title="CG"))
    db_session.flush()
    rec = _recommendation(db_session)
    rec.analyst_id = analyst.id
    rec.asset, rec.side = "BTCUSDT", "LONG"
    rec.entry, rec.stop_loss = Decimal("100000"), Decimal("95000")
    rec.targets = [{"price": "110000", "close_percent": 50.0},
                   {"price": "120000", "close_percent": 50.0}]
    db_session.flush()
    notifier = TelegramNotifier.__new__(TelegramNotifier)
    notifier._bot_username = "TestBot"
    notifier.ptb_app = None
    notifier.card_quote_reader = None
    notifier.native_spot_card_quote_reader = None
    sent_texts = []

    async def send_message(chat_id, text, **kwargs):
        sent_texts.append(text)
        raise TimedOut("transport lost after contact")

    notifier.bot = SimpleNamespace(send_message=send_message)
    repo = RecommendationRepository()
    outbox = PublicationOutboxService(repo, notifier)
    create, = outbox.enqueue_create_deliveries(db_session, rec.id, [CHANNEL])
    db_session.commit()
    return SimpleNamespace(db=db_session, rec=rec, repo=repo,
                           notifier=notifier, outbox=outbox,
                           create=create, sent_texts=sent_texts)


def _reader(posts):
    def read(source):
        return PublicChannelSnapshot(
            source, datetime.now(timezone.utc), tuple(posts), 1, False, None)
    return read


@pytest.mark.asyncio
async def test_real_create_uncertain_settles_automatically_no_resend(scene):
    # Production creation shape: no payload text at enqueue.
    assert not (scene.create.payload_json or {}).get("text")
    result = await scene.outbox._deliver_one(
        scene.create.id, scene.repo._to_entity(scene.rec))
    assert result["bucket"] == "failed"
    scene.db.expire_all()
    row = scene.db.query(PublicationDelivery).filter_by(
        id=scene.create.id).one()
    assert row.status == "FAILED"
    assert row.last_error == "CREATE_SEND_UNCONFIRMED"
    # Exact rendered card was stamped before Telegram contact.
    assert len(scene.sent_texts) == 1
    assert row.payload_json["text"] == scene.sent_texts[0]
    attempt = datetime.fromisoformat(
        row.payload_json["send_attempt_started_at"])
    reader = _reader([
        PublicPostSnapshot(400, attempt - timedelta(hours=1), "older",
                           False, False),
        PublicPostSnapshot(401, attempt + timedelta(seconds=3),
                           scene.sent_texts[0], False, False)])
    verdicts = await scene.outbox.reconcile_uncertain_once(reader=reader)
    assert verdicts[0]["verdict"] == "sent_recorded"
    scene.db.expire_all()
    row = scene.db.query(PublicationDelivery).filter_by(
        id=scene.create.id).one()
    assert row.status == "SENT" and row.telegram_message_id == 401
    published = scene.db.query(PublishedMessage).filter_by(
        recommendation_id=scene.rec.id,
        telegram_channel_id=CHANNEL).one()
    assert published.telegram_message_id == 401
    assert len(scene.sent_texts) == 1  # settled, never resent


@pytest.mark.asyncio
async def test_proven_absence_allows_one_row_once_and_claim_blocks_repeat(scene):
    await scene.outbox._deliver_one(
        scene.create.id, scene.repo._to_entity(scene.rec))
    scene.db.expire_all()
    row = scene.db.query(PublicationDelivery).filter_by(
        id=scene.create.id).one()
    attempt = datetime.fromisoformat(
        row.payload_json["send_attempt_started_at"])
    reads = []

    def reader(source):
        reads.append(source)
        return PublicChannelSnapshot(
            source, datetime.now(timezone.utc),
            (PublicPostSnapshot(400, attempt - timedelta(hours=1),
                                "older", False, False),
             PublicPostSnapshot(402, attempt + timedelta(minutes=2),
                                "other", False, False)),
            1, False, None)

    verdicts = await scene.outbox.reconcile_uncertain_once(reader=reader)
    assert [v["verdict"] for v in verdicts] == ["resend_allowed"]
    # Immediate repeat: row is PENDING for the one atomic send claim,
    # not uncertain, so no second read and no second allowance.
    assert await scene.outbox.reconcile_uncertain_once(reader=reader) == []
    assert len(reads) == 1
    assert len(scene.sent_texts) == 1


def test_inconclusive_backs_off_and_is_not_reread_immediately(db_session):
    db_session.add(Channel(analyst_id=1, telegram_channel_id=CHANNEL,
                           username="cgchan", title="CG"))
    now = datetime.now(timezone.utc)
    row = PublicationDelivery(
        recommendation_id=None, telegram_channel_id=CHANNEL,
        operation="CREATE", status="FAILED", idempotency_key="auto-backoff",
        attempts=1, last_error="CREATE_SEND_UNCONFIRMED",
        next_attempt_at=now - timedelta(minutes=1),
        payload_json={"text": "card",
                      "send_attempt_started_at": now.isoformat()})
    db_session.add(row)
    db_session.flush()
    reads = []

    def reader(source):
        reads.append(source)
        return PublicChannelSnapshot(source, now, (), 1, False,
                                     "SOURCE_UNAVAILABLE")

    verdicts = reconcile_uncertain(db_session, reader=reader, now=now)
    assert verdicts[0]["verdict"] == "inconclusive"
    assert row.next_attempt_at.replace(tzinfo=timezone.utc) >= (
        now + timedelta(minutes=15))
    assert reconcile_uncertain(db_session, reader=reader, now=now) == []
    assert len(reads) == 1
    assert row.status == "FAILED"  # sealed, never blindly resent


@pytest.mark.asyncio
async def test_worker_runs_automatic_reconciliation(scene):
    scene.outbox.process_due_once = AsyncMock(return_value=0)

    async def reconcile(limit=5):
        scene.outbox._stop_event.set()
        return [{"delivery_id": 1, "verdict": "inconclusive"}]

    scene.outbox.reconcile_uncertain_once = AsyncMock(side_effect=reconcile)
    await asyncio.wait_for(
        scene.outbox.run_worker(interval_seconds=0.01), timeout=5)
    scene.outbox.reconcile_uncertain_once.assert_awaited_once_with(limit=5)
