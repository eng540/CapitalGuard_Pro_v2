from contextlib import contextmanager
from datetime import datetime, timezone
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
)
from capitalguard.infrastructure.db.repository import RecommendationRepository


@contextmanager
def _session_scope_for(session):
    yield session


def _recommendation(session):
    recommendation = Recommendation(
        analyst_id=1,
        asset="ETHUSDT",
        side="SHORT",
        entry=Decimal("2000"),
        stop_loss=Decimal("2050"),
        targets=[{"price": "1950", "close_percent": 100.0}],
        status=RecommendationStatusEnum.PENDING,
        order_type=OrderTypeEnum.LIMIT,
        market="Futures",
        is_shadow=False,
    )
    session.add(recommendation)
    session.flush()
    return recommendation


def test_enqueue_create_delivery_is_idempotent(db_session):
    recommendation = _recommendation(db_session)
    service = PublicationOutboxService(RecommendationRepository(), MagicMock())

    first = service.enqueue_create_deliveries(db_session, recommendation.id, [-1001, -1002])
    second = service.enqueue_create_deliveries(db_session, recommendation.id, [-1001, -1002])

    assert len(first) == 2
    assert len(second) == 2
    assert db_session.query(PublicationDelivery).filter_by(recommendation_id=recommendation.id).count() == 2
    assert db_session.query(PublicationDelivery).filter_by(
        recommendation_id=recommendation.id,
        status=PublicationDeliveryStatus.PENDING.value,
    ).count() == 2


@pytest.mark.asyncio
async def test_outbox_marks_delivery_sent_and_persists_message(db_session, monkeypatch):
    recommendation = _recommendation(db_session)
    repo = RecommendationRepository()
    notifier = MagicMock()
    notifier.bot_username = "TestBot"
    notifier.post_to_channel = AsyncMock(return_value=(-1001, 501))
    service = PublicationOutboxService(repo, notifier)
    delivery = service.enqueue_create_deliveries(db_session, recommendation.id, [-1001])[0]
    db_session.flush()
    monkeypatch.setattr(
        "capitalguard.application.services.publication_outbox_service.session_scope",
        lambda: _session_scope_for(db_session),
    )

    result = await service._deliver_one(delivery.id, repo._to_entity(recommendation))

    assert result["bucket"] == "success"
    saved = db_session.query(PublicationDelivery).filter_by(id=delivery.id).one()
    assert saved.status == PublicationDeliveryStatus.SENT.value
    assert saved.telegram_message_id == 501
    assert db_session.query(PublishedMessage).filter_by(
        recommendation_id=recommendation.id,
        telegram_channel_id=-1001,
    ).count() == 1


@pytest.mark.asyncio
async def test_outbox_records_terminal_failure(db_session, monkeypatch):
    recommendation = _recommendation(db_session)
    repo = RecommendationRepository()
    notifier = MagicMock()
    notifier.bot_username = "TestBot"
    notifier.post_to_channel = AsyncMock(side_effect=RuntimeError("telegram unavailable"))
    service = PublicationOutboxService(repo, notifier, max_attempts=1)
    delivery = service.enqueue_create_deliveries(db_session, recommendation.id, [-1002])[0]
    db_session.flush()
    monkeypatch.setattr(
        "capitalguard.application.services.publication_outbox_service.session_scope",
        lambda: _session_scope_for(db_session),
    )

    result = await service._deliver_one(delivery.id, repo._to_entity(recommendation))

    assert result["bucket"] == "failed"
    saved = db_session.query(PublicationDelivery).filter_by(id=delivery.id).one()
    assert saved.status == PublicationDeliveryStatus.FAILED.value
    assert saved.last_error == "RuntimeError"
    assert "telegram unavailable" not in saved.last_error


@pytest.mark.asyncio
async def test_outbox_recovers_after_transient_failure_without_duplicate_message(db_session, monkeypatch):
    recommendation = _recommendation(db_session)
    repo = RecommendationRepository()
    notifier = MagicMock()
    notifier.bot_username = "TestBot"
    notifier.post_to_channel = AsyncMock(side_effect=[RuntimeError("temporary outage"), (-1003, 701)])
    service = PublicationOutboxService(repo, notifier, max_attempts=2)
    delivery = service.enqueue_create_deliveries(db_session, recommendation.id, [-1003])[0]
    db_session.flush()
    monkeypatch.setattr(
        "capitalguard.application.services.publication_outbox_service.session_scope",
        lambda: _session_scope_for(db_session),
    )

    first = await service._deliver_one(delivery.id, repo._to_entity(recommendation))
    delivery.next_attempt_at = datetime.now(timezone.utc)  # backoff elapsed
    db_session.commit()
    second = await service._deliver_one(delivery.id, repo._to_entity(recommendation))

    assert first["bucket"] == "retry"
    assert second["bucket"] == "success"
    saved = db_session.query(PublicationDelivery).filter_by(id=delivery.id).one()
    assert saved.status == PublicationDeliveryStatus.SENT.value
    assert saved.telegram_message_id == 701
    assert db_session.query(PublishedMessage).filter_by(
        recommendation_id=recommendation.id,
        telegram_channel_id=-1003,
    ).count() == 1


@pytest.mark.asyncio
async def test_outbox_update_delivery_edits_existing_message(db_session, monkeypatch):
    recommendation = _recommendation(db_session)
    repo = RecommendationRepository()
    notifier = MagicMock()
    notifier.bot_username = "TestBot"
    notifier.edit_recommendation_card_by_ids = AsyncMock(return_value=True)
    service = PublicationOutboxService(repo, notifier)
    db_session.add(PublishedMessage(
        recommendation_id=recommendation.id,
        telegram_channel_id=-1001,
        telegram_message_id=501,
    ))
    delivery = service.enqueue_operation(
        db_session,
        recommendation.id,
        [-1001],
        "UPDATE",
        "event:42",
    )[0]
    db_session.flush()
    monkeypatch.setattr(
        "capitalguard.application.services.publication_outbox_service.session_scope",
        lambda: _session_scope_for(db_session),
    )

    result = await service._deliver_one(delivery.id, repo._to_entity(recommendation))

    assert result["bucket"] == "success"
    notifier.edit_recommendation_card_by_ids.assert_awaited_once()
    assert db_session.query(PublicationDelivery).filter_by(id=delivery.id).one().status == PublicationDeliveryStatus.SENT.value


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["REPLY", "CLOSE"])
async def test_outbox_reply_and_close_delivery_use_payload(db_session, monkeypatch, operation):
    recommendation = _recommendation(db_session)
    repo = RecommendationRepository()
    notifier = MagicMock()
    notifier.post_notification_reply = AsyncMock(return_value=601)
    service = PublicationOutboxService(repo, notifier)
    db_session.add(PublishedMessage(
        recommendation_id=recommendation.id,
        telegram_channel_id=-1001,
        telegram_message_id=501,
    ))
    create, = service.enqueue_create_deliveries(db_session, recommendation.id, [-1001])
    create.status, create.telegram_message_id = 'SENT', 501
    delivery = service.enqueue_operation(
        db_session,
        recommendation.id,
        [-1001],
        operation,
        f"event:{operation.lower()}",
        payload={"text": f"{operation} update"},
    )[0]
    db_session.flush()
    monkeypatch.setattr(
        "capitalguard.application.services.publication_outbox_service.session_scope",
        lambda: _session_scope_for(db_session),
    )

    result = await service._deliver_one(delivery.id, repo._to_entity(recommendation))

    assert result["bucket"] == "success"
    notifier.post_notification_reply.assert_awaited_once_with(-1001, 501, f"{operation} update · #1", require_reply=True)
    saved = db_session.query(PublicationDelivery).filter_by(id=delivery.id).one()
    assert saved.status == PublicationDeliveryStatus.SENT.value
    assert saved.telegram_message_id == 501  # original, for existing consumers
    assert saved.payload_json["telegram_reply_message_id"] == 601


def test_outbox_allows_multiple_update_events_for_same_channel(db_session):
    recommendation = _recommendation(db_session)
    service = PublicationOutboxService(RecommendationRepository(), MagicMock())

    first = service.enqueue_operation(db_session, recommendation.id, [-1001], "UPDATE", "event:1")
    second = service.enqueue_operation(db_session, recommendation.id, [-1001], "UPDATE", "event:2")

    assert first[0].id != second[0].id
    assert db_session.query(PublicationDelivery).filter_by(
        recommendation_id=recommendation.id,
        telegram_channel_id=-1001,
        operation="UPDATE",
    ).count() == 2


@pytest.mark.asyncio
async def test_follower_notice_goes_only_to_the_private_destination(db_session, monkeypatch):
    from capitalguard.infrastructure.db.models import RecommendationChannelRef

    rec = _recommendation(db_session)
    repo = RecommendationRepository()
    notifier = MagicMock()
    notifier.send_private_text = AsyncMock(return_value=(123456, 21))
    notifier.post_notification_reply = AsyncMock()
    service = PublicationOutboxService(repo, notifier)
    delivery = service.enqueue_operation(db_session, rec.id, [123456], 'FOLLOWER_NOTICE', 'fixture',
                                         {'text': 'Historical review; no execution verified'})[0]
    same = service.enqueue_operation(db_session, rec.id, [123456], 'FOLLOWER_NOTICE', 'fixture',
                                     {'text': 'Historical review; no execution verified'})[0]
    assert delivery.id == same.id
    assert db_session.query(RecommendationChannelRef).filter_by(recommendation_id=rec.id).count() == 0
    monkeypatch.setattr('capitalguard.application.services.publication_outbox_service.session_scope',
                        lambda: _session_scope_for(db_session))
    result = await service._deliver_one(delivery.id, repo._to_entity(rec))
    assert result['bucket'] == 'success'
    notifier.send_private_text.assert_awaited_once_with(123456, 'Historical review; no execution verified')
    notifier.post_notification_reply.assert_not_awaited()
    assert delivery.status == PublicationDeliveryStatus.SENT.value
    assert db_session.query(PublishedMessage).filter_by(recommendation_id=rec.id).count() == 0


@pytest.mark.asyncio
async def test_plan_outbox_reuses_exact_sent_create_identity_for_update(db_session, monkeypatch):
    from capitalguard.domain.entry_plan import EntryPlan
    from capitalguard.application.services.plan_source_access import resolve_plan_source

    rec = _recommendation(db_session)
    rec.market, rec.side = 'Spot', 'LONG'
    rec.native_order_kind, rec.native_acceptance_revision = 'PLAN', 'telegram-plan:outbox-fixture'
    rec.entry_plan_terms = EntryPlan.from_terms([{'price': 2000}]).as_terms()
    db_session.flush()
    repo = RecommendationRepository()
    notifier = MagicMock()
    notifier.bot_username = 'Synthetic'
    notifier.post_to_channel = AsyncMock(return_value=(-1001, 501))
    notifier.edit_recommendation_card_by_ids = AsyncMock(return_value=True)
    outbox = PublicationOutboxService(repo, notifier)
    monkeypatch.setattr('capitalguard.application.services.publication_outbox_service.session_scope',
                        lambda: _session_scope_for(db_session))
    create, = outbox.enqueue_create_deliveries(db_session, rec.id, [-1001])
    assert resolve_plan_source(db_session, create.id) is None
    assert (await outbox._deliver_one(create.id, repo._to_entity(rec)))['bucket'] == 'success'
    notifier.post_to_channel.assert_awaited_once()
    kwargs = dict(notifier.post_to_channel.await_args.kwargs)
    assert callable(kwargs.pop('attempted_text_sink'))
    assert kwargs == {'plan_delivery_id': create.id, 'display_number': 1, 'channel_name': None, 'channel_url': None}
    assert resolve_plan_source(db_session, create.id).message_id == 501
    edit, = outbox.enqueue_operation(db_session, rec.id, [-1001], 'UPDATE', 'verified-event')
    assert (await outbox._deliver_one(edit.id, repo._to_entity(rec)))['bucket'] == 'success'
    assert notifier.edit_recommendation_card_by_ids.await_args.kwargs == {'plan_delivery_id': create.id, 'display_number': 1, 'channel_name': None, 'channel_url': 'https://t.me/c/1/501'}
    assert edit.id != create.id
    assert (await outbox._deliver_one(edit.id, repo._to_entity(rec)))['bucket'] == 'skipped'
