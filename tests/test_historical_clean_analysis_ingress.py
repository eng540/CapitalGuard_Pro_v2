import asyncio
from datetime import datetime, timezone
from pathlib import Path
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from telegram import Chat, MessageOriginChannel

from capitalguard.application.services.historical_ai_routing import NON_SIGNAL, PROVIDER_FAILURE, RoutingDecision
from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
from capitalguard.infrastructure.db.models import (
    ChannelCatalog, HistoricalForwardReceipt, HistoricalMessageRevision, HistoricalReplayRun, HistoricalSignal,
)
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.telegram import historical_forwarding_handler as h


@pytest.mark.parametrize("failure,valid_scope,numeric,persisted", [
    ("AI_NON_TRADE_ANALYSIS", True, False, True),
    ("AI_NON_TRADE_ANALYSIS", False, False, False),
    ("AI_NON_TRADE_ANALYSIS", True, True, False),
    ("AI_NO_SIGNAL", True, False, False),
    ("AI_NON_TRADE_TEST", True, False, False),
    ("AI_NON_TRADE_SHOWCASE", True, False, False),
    ("AI_MALFORMED_OUTPUT", True, False, False),
    ("AI_PROVIDER_UNAVAILABLE", True, False, False),
])
def test_only_positive_clean_text_analysis_reaches_existing_private_study(db_session, monkeypatch, failure, valid_scope, numeric, persisted):
    owner = UserRepository(db_session).find_or_create(telegram_id=913820, first_name="Analysis fixture")
    source = Chat(-100913820, "channel", title="Fixture source title", username="fixture_name")
    catalog = ChannelCatalog(telegram_channel_id=source.id, channel_code="COHORT-TEST", public_ref="COHORT-TEST", title="Fixture channel")
    db_session.add(catalog)
    db_session.flush()
    batch = HistoricalForwardingService().start_batch(
        db_session, channel_catalog_id=catalog.id, requested_by_user_id=owner.id, expected_source_chat_id=source.id,
    )
    post_time = datetime(2025, 1, 1, tzinfo=timezone.utc)
    text = "Market analysis: uncertain" + (" near ٥" if numeric else "")
    mock_message = SimpleNamespace(
        chat_id=owner.telegram_user_id, message_id=21, text=text, caption=None, date=post_time,
        edit_date=None, reply_to_message=None, photo=None,
        forward_origin=MessageOriginChannel(post_time, source, 77, author_signature="Fixture author"),
        reply_text=AsyncMock(),
    )
    update = SimpleNamespace(message=mock_message, effective_chat=SimpleNamespace(type="private"))
    context = SimpleNamespace(user_data={h.BATCH_KEY: batch.id} if valid_scope else {})
    outcome = PROVIDER_FAILURE if failure == "AI_PROVIDER_UNAVAILABLE" else NON_SIGNAL
    decision = RoutingDecision(outcome, False, "UNPARSED", "ai_service", {}, failure)
    monkeypatch.setenv("AI_SERVICE_URL", "https://fixture.test")
    monkeypatch.setattr(h, "single_truth_live", lambda: False)
    if failure == "AI_NON_TRADE_ANALYSIS":
        # Use the real configured text router and gate, stubbing only its transport.
        async def read(_text):
            return {"status": "error", "error_code": "non_trade_analysis", "data": None}
        monkeypatch.setattr(h, "make_http_ai_call", lambda *a, **kw: read)
    else:
        monkeypatch.setattr(h, "make_http_ai_call", lambda *a, **kw: None)
        monkeypatch.setattr(h, "make_ai_first_call", lambda *_: (None, {}))
        monkeypatch.setattr(h, "route_text_ai_first_verified", AsyncMock(return_value=(decision, [])))
        monkeypatch.setattr(h, "gate_ai_decision", lambda *a: (decision, None))
        monkeypatch.setattr(h, "live_record", lambda *a: None)
    monkeypatch.setattr(h, "defer_empty_read", AsyncMock(return_value=False))
    monkeypatch.setattr(h, "defer_provider_failure", AsyncMock(return_value=False))
    monkeypatch.setattr(h, "verdict_already_sent", lambda *_: False)
    monkeypatch.setattr(h, "mark_retry_done", lambda *_: None)
    monkeypatch.setattr(h, "queue_telegram_after_commit", lambda *_: False)
    reject = AsyncMock()
    monkeypatch.setattr(h, "_reject_unstaged", reject)
    asyncio.run(unwrap(h.direct_historical_forward_handler)(update, context, db_session, owner))
    if persisted:
        receipt = db_session.scalar(select(HistoricalForwardReceipt))
        assert receipt is not None and receipt.source_chat_id == source.id and receipt.source_message_id == 77
        assert receipt.metadata_json == {"channel_message_classification": {"kind": "ANALYSIS_WITHOUT_NUMBERS"}}
        assert receipt.raw_text is None and receipt.evidence_id is None
        reject.assert_not_called()
        mock_message.reply_text.assert_awaited_once()
    else:
        assert db_session.scalar(select(HistoricalForwardReceipt)) is None
        reject.assert_awaited_once_with(mock_message, outcome, failure)
    for model in (HistoricalMessageRevision, HistoricalSignal, HistoricalReplayRun):
        assert db_session.scalar(select(func.count()).select_from(model)) == 0


def test_existing_ai_transport_preserves_only_explicit_content_only_analysis(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "ai_service"))
    from main import ParseRequest, parse_trade_text
    from services import llm_parser

    assert llm_parser._classify_llm_output('{"message_kind":"ANALYSIS"}') == ("analysis", None)
    for raw in ('{"message_kind":"SHOWCASE"}', '{"message_kind":"TEST"}', '{}',
                '{"message_kind":"ANALYSIS","notes":"other content"}', '{"error":"no signal"}'):
        assert llm_parser._classify_llm_output(raw) == ("content", None)

    fake_route = SimpleNamespace(
        protocol="openai", model="fixture", extra_body={}, timeout=3, api_url="https://fixture.test",
        headers=lambda: {}, provider="fixture", route_name="fixture",
    )
    router = SimpleNamespace(routes_for=lambda _: [fake_route], record_success=lambda _: None)
    monkeypatch.setattr(llm_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(llm_parser, "router_enabled", lambda: True)
    monkeypatch.setattr(llm_parser, "extract_text_response", lambda _: '{"message_kind":"ANALYSIS"}')
    transport = AsyncMock(return_value=(True, {}, 200, None, None, {}))
    monkeypatch.setattr(llm_parser, "_post_with_retries", transport)
    reply = asyncio.run(parse_trade_text(ParseRequest(user_id=1, text="Market analysis: uncertain", ai_only=True)))
    assert reply.status == "error" and reply.error_code == "non_trade_analysis" and reply.data is None
    transport.assert_awaited_once()


@pytest.mark.parametrize("commits", [True, False])
def test_classified_analysis_acknowledgement_after_own_receipt_commit_only(db_session, monkeypatch, commits):
    from unittest.mock import Mock
    from capitalguard.application.services.historical_forwarding_service import ForwardedMessageInput
    from capitalguard.infrastructure.db import uow

    owner = UserRepository(db_session).find_or_create(telegram_id=913830, first_name="Commit fixture")
    catalog = ChannelCatalog(telegram_channel_id=-100913830, channel_code="COMMIT-TEST", public_ref="COMMIT-TEST", title="Fixture")
    db_session.add(catalog)
    db_session.flush()
    service = HistoricalForwardingService()
    batch = service.start_batch(db_session, channel_catalog_id=catalog.id, requested_by_user_id=owner.id,
                                expected_source_chat_id=catalog.telegram_channel_id)
    original = ForwardedMessageInput(receiver_chat_id=owner.telegram_user_id, receiver_message_id=1,
                                     forwarding_user_id=owner.id, source_chat_id=catalog.telegram_channel_id,
                                     source_message_id=89, source_origin_type="CHANNEL",
                                     source_message_timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc),
                                     raw_text="Market analysis: uncertainty")
    observed = []
    original_commit = db_session.commit

    def commit():
        if not commits:
            raise RuntimeError("Synthetic commit failure")
        original_commit()
        observed.append("COMMIT")

    async def receive(text, **kwargs):
        observed.append("CLASSIFICATION_ACK" if "حُفظ معرّف الرسالة" in text else "SAFE_FAILURE")

    message = SimpleNamespace(message_id=1, reply_text=AsyncMock(side_effect=receive))
    update = SimpleNamespace(effective_user=None, effective_message=message)
    monkeypatch.setattr(db_session, "commit", commit)
    monkeypatch.setattr(uow, "SessionScoped", Mock(return_value=db_session))

    @uow.uow_transaction
    async def handler(update, context, db_session, db_user):
        receipt = service.stage_clean_analysis(db_session, batch_id=batch.id, message=original)
        assert receipt is not None and receipt.validation_status == "CLASSIFIED_ONLY"
        await h._acknowledge_classified_analysis(db_session, message)
        assert observed == []  # flush alone does not produce a success reply

    if commits:
        asyncio.run(handler(update, None))
        assert observed == ["COMMIT", "CLASSIFICATION_ACK"]
    else:
        with pytest.raises(RuntimeError, match="Synthetic commit failure"):
            asyncio.run(handler(update, None))
        assert observed == ["SAFE_FAILURE"]
