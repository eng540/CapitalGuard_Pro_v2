from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Chat, MessageOriginChannel

from capitalguard.application.services.historical_reputation_service import HistoricalReputationService
from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
from capitalguard.infrastructure.db.models import PublicationDelivery, PublishedMessage, Recommendation, User
from capitalguard.interfaces.telegram import historical_forwarding_handler as handler
from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
from tests.test_historical_forwarding_auto_progression import FakeProvider, SOURCE_TIME, _auto_batch
from tests.test_historical_handler_routing import RAW


FALLBACK_TEXT = "BTCUSDT SHORT FUTURES\nEntry: 100\nStop Loss: 105\nTP1: 90"


@pytest.mark.asyncio
@pytest.mark.parametrize("own_publication", [False, True])
async def test_missing_ai_selects_only_declared_fallback_and_keeps_accounting_separate(db_session, monkeypatch, own_publication):
    batch, receipt, _, _ = _auto_batch(db_session, raw_text=FALLBACK_TEXT)
    receipt.metadata_json = {**receipt.metadata_json, "intake_mode": "DIRECT_AUTO"}
    if own_publication:
        owner = User(telegram_user_id=9009, first_name="Lab", is_active=True)
        db_session.add(owner)
        db_session.flush()
        recommendation = Recommendation(analyst_id=owner.id, asset="BTCUSDT", side="SHORT", market="Futures",
                                         entry=100, stop_loss=105, targets=[{"price": 90, "close_percent": 100}])
        db_session.add(recommendation)
        db_session.flush()
        coordinates = {"recommendation_id": recommendation.id, "telegram_channel_id": receipt.source_chat_id,
                       "telegram_message_id": receipt.source_message_id}
        db_session.add(PublishedMessage(**coordinates))
        db_session.add(PublicationDelivery(**coordinates, operation="CREATE", status="SENT", sent_at=SOURCE_TIME,
                                           idempotency_key="own-publication-lab"))
    db_session.flush()
    source_chat = Chat(receipt.source_chat_id, "channel", title="Lab")
    message = SimpleNamespace(chat_id=receipt.receiver_chat_id, message_id=receipt.receiver_message_id,
        text=FALLBACK_TEXT, caption=None, photo=[], date=SOURCE_TIME, reply_text=AsyncMock(),
        forward_origin=MessageOriginChannel(SOURCE_TIME, source_chat, receipt.source_message_id))
    update = SimpleNamespace(message=message, effective_chat=SimpleNamespace(type="private"))
    context = SimpleNamespace(user_data={})
    monkeypatch.delenv("AI_SERVICE_URL", raising=False)
    monkeypatch.setattr(handler, "single_truth_live", lambda: False)
    monkeypatch.setattr(handler, "mark_retry_done", lambda *_: None)
    monkeypatch.setattr(handler, "_queue_direct_intake_result", AsyncMock())
    monkeypatch.setattr(handler, "queue_telegram_after_commit", lambda *_: False)
    monkeypatch.setattr(handler.HistoricalForwardingService, "is_finished_single_redelivery", lambda *_: False)
    monkeypatch.setattr(handler.FrictionlessIngestionService, "preauthorized_study_source", lambda *a, **k: None)
    monkeypatch.setattr(handler.FrictionlessIngestionService, "stage_owned_direct_intake", lambda *a, **k: (batch, receipt, True))
    await RAW(update, context, db_session, SimpleNamespace(id=receipt.forwarding_user_id))
    projection = receipt.metadata_json["semantic_projection"]
    assert receipt.metadata_json["ai_routing"]["mode"] == "LOCAL_FALLBACK"
    assert projection["reading_source"] == "local_fallback" and projection["status"] == "SUCCESS"
    provider = FakeProvider()
    outcome = HistoricalForwardingService().auto_progress_canonical_batch(db_session, batch_id=batch.id,
        replay_end=SOURCE_TIME + timedelta(minutes=10), limit=1, provider=provider)
    assert provider.calls > 0 and not handler._semantic_review_block(outcome["items"][0])
    reading = receipt.metadata_json["decision_reading"]
    card = build_single_result_card(handler._mark_market_assumption(reading, projection),
        temporal_route="HISTORICAL_CANDIDATE", provenance=projection, replay_result=outcome["items"][0]).text
    # Declared fallback is announced on the private preview/confirm only,
    # never on the result card (provenance stays in the record above).
    assert "بديل محلي" not in card and "اختبار من منشور النظام" not in card and "سجل الأداء" not in card
    assert HistoricalReputationService.summarize(db_session).total_signals == (0 if own_publication else 1)
    assert HistoricalReputationService.quality_report(db_session).total_signals == (0 if own_publication else 1)
