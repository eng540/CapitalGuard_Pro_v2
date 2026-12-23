"""A2 (P3/E-H2): a card-build failure must never be published publicly."""
from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.infrastructure.db.models import (
    OrderTypeEnum,
    PublicationDelivery,
    PublicationDeliveryStatus,
    PublishedMessage,
    Recommendation,
    RecommendationStatusEnum,
    User,
)
from capitalguard.infrastructure.db.repository import RecommendationRepository
from capitalguard.infrastructure.notify.telegram import TelegramNotifier
from capitalguard.interfaces.telegram import ui_texts

ANALYST_CHAT = 777001


@contextmanager
def _scope(session):
    yield session


def _setup(session):
    user = User(telegram_user_id=ANALYST_CHAT)
    session.add(user)
    session.flush()
    rec = Recommendation(
        analyst_id=user.id, asset="ETHUSDT", side="SHORT", entry=Decimal("2000"),
        stop_loss=Decimal("2050"), targets=[{"price": "1950", "close_percent": 100.0}],
        status=RecommendationStatusEnum.PENDING, order_type=OrderTypeEnum.LIMIT,
        market="Futures", is_shadow=False,
    )
    session.add(rec)
    session.flush()
    return rec


def _real_notifier():
    """Real TelegramNotifier (real post/edit code) with a mocked Telegram bot."""
    n = TelegramNotifier.__new__(TelegramNotifier)
    n.bot = MagicMock()
    n.bot.send_message = AsyncMock(return_value=MagicMock(message_id=501, chat_id=-1001))
    n.bot.edit_message_text = AsyncMock()
    n._bot_username = "TestBot"
    n.ptb_app = None
    return n


def _force_build_failure(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("forced build failure")
    monkeypatch.setattr(ui_texts, "build_channel_face_text", boom)


def _patch_scope(monkeypatch, session):
    monkeypatch.setattr(
        "capitalguard.application.services.publication_outbox_service.session_scope",
        lambda: _scope(session),
    )


@pytest.mark.asyncio
async def test_build_raises_only_when_asked(monkeypatch):
    _force_build_failure(monkeypatch)
    rec = MagicMock()
    assert "تعذّر عرض البطاقة" in await ui_texts.build_trade_card_text(rec, "B")  # private views unchanged
    with pytest.raises(ui_texts.CardBuildError):
        await ui_texts.build_trade_card_text(rec, "B", raise_on_error=True)


@pytest.mark.asyncio
async def test_create_build_failure_publishes_nothing_and_fails_visibly(db_session, monkeypatch):
    rec = _setup(db_session)
    repo = RecommendationRepository()
    notifier = _real_notifier()
    notifier.send_private_text = AsyncMock()
    service = PublicationOutboxService(repo, notifier, max_attempts=5)
    delivery = service.enqueue_create_deliveries(db_session, rec.id, [-1001])[0]
    db_session.flush()
    _patch_scope(monkeypatch, db_session)
    _force_build_failure(monkeypatch)

    result = await service._deliver_one(delivery.id, repo._to_entity(rec))

    assert result["bucket"] == "failed"
    assert result["item"]["error"] == "CARD_BUILD_FAILED"
    notifier.bot.send_message.assert_not_called()  # nothing public (the analyst notice is mocked above it)
    saved = db_session.query(PublicationDelivery).filter_by(id=delivery.id).one()
    assert saved.status == PublicationDeliveryStatus.FAILED.value  # terminal on first attempt, not RETRY, not SENT
    assert saved.last_error == "CARD_BUILD_FAILED"
    assert saved.sent_at is None
    assert db_session.query(PublishedMessage).filter_by(recommendation_id=rec.id).count() == 0
    notifier.send_private_text.assert_awaited_once()
    assert notifier.send_private_text.await_args.args[0] == ANALYST_CHAT


@pytest.mark.asyncio
async def test_update_build_failure_does_not_edit_and_fails_visibly(db_session, monkeypatch):
    rec = _setup(db_session)
    repo = RecommendationRepository()
    notifier = _real_notifier()
    notifier.send_private_text = AsyncMock()
    service = PublicationOutboxService(repo, notifier, max_attempts=5)
    db_session.add(PublishedMessage(recommendation_id=rec.id, telegram_channel_id=-1001, telegram_message_id=501))
    delivery = service.enqueue_operation(db_session, rec.id, [-1001], "UPDATE", "event:1")[0]
    db_session.flush()
    _patch_scope(monkeypatch, db_session)
    _force_build_failure(monkeypatch)

    result = await service._deliver_one(delivery.id, repo._to_entity(rec))

    assert result["bucket"] == "failed"
    notifier.bot.edit_message_text.assert_not_called()
    saved = db_session.query(PublicationDelivery).filter_by(id=delivery.id).one()
    assert saved.status == PublicationDeliveryStatus.FAILED.value
    assert saved.status != PublicationDeliveryStatus.SENT.value
    notifier.send_private_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_analyst_notice_failure_does_not_hide_failed_record(db_session, monkeypatch):
    rec = _setup(db_session)
    repo = RecommendationRepository()
    notifier = _real_notifier()
    notifier.send_private_text = AsyncMock(side_effect=RuntimeError("telegram down"))
    service = PublicationOutboxService(repo, notifier)
    delivery = service.enqueue_create_deliveries(db_session, rec.id, [-1001])[0]
    db_session.flush()
    _patch_scope(monkeypatch, db_session)
    _force_build_failure(monkeypatch)

    result = await service._deliver_one(delivery.id, repo._to_entity(rec))

    assert result["bucket"] == "failed"
    assert db_session.query(PublicationDelivery).filter_by(id=delivery.id).one().status == "FAILED"
