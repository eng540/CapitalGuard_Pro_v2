"""Existing AI-first reader and Direct intake, without a live model call or Telegram effects."""
import asyncio
from datetime import datetime, timezone
from inspect import unwrap
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select
from telegram import Chat, MessageOriginChannel

from capitalguard.infrastructure.db.models import HistoricalForwardReceipt, HistoricalReplayRun, PublicationDelivery, Recommendation
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.telegram import historical_forwarding_handler as handler


PAPER_PLAN = "\n".join((
    "Synthetic paper trade signal • QA lab only",
    "#BTCUSDT LONG Spot",
    "Entry: 45000",
    "Stop: 44500",
    "TP1: 46000 (100%)",
))
def _original_or_reader_note(content, original):
    # Phase-10 targeted re-ask: the first ask is the original text verbatim;
    # a re-ask appends the reader note (missing share/weight fields named,
    # no values) after the untouched original. Never a rewrite of it.
    return content == original or content.startswith(original + "\n\nReader note:")


MODEL_READING = {
    "message_kind": "SIGNAL", "entry_kind": "LIMIT", "event_kind": "INITIAL", "values_basis": "STATED",
    "asset": "BTCUSDT", "side": "LONG", "market": "SPOT", "entry": 45000, "stop_loss": 44500,
    "targets": [{"price": 46000, "close_percent": 100}],
}


@pytest.fixture
def model_service(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "ai_service"))
    from main import ParseRequest, parse_trade_text
    from services import llm_parser

    route = SimpleNamespace(
        protocol="openai", model="fixture", extra_body={}, timeout=3, api_url="https://fixture.test",
        headers=lambda: {}, provider="fixture", route_name="fixture",
    )
    router = SimpleNamespace(routes_for=lambda _: [route], record_success=lambda _: None)
    monkeypatch.setattr(llm_parser, "get_provider_router", lambda: router)
    return llm_parser, ParseRequest, parse_trade_text


@pytest.mark.parametrize("text,model_output,verified,stages", [
    (PAPER_PLAN, MODEL_READING, True, True),
    (PAPER_PLAN, MODEL_READING, True, "rollback"),
    (PAPER_PLAN, {"error": "Could not recognize a valid signal"}, True, "scheduled"),
    (PAPER_PLAN, MODEL_READING, False, False),
    (PAPER_PLAN, {**MODEL_READING, "message_kind": "TEST"}, True, "photo"),
    (PAPER_PLAN.replace("Entry: 45000", "Entry: at market"),
     {**MODEL_READING, "entry": None, "entry_kind": "MARKET"}, True, "pending"),
    ("System check only: these are dummy UI numbers, not a trade plan.\n" + PAPER_PLAN,
     {**MODEL_READING, "message_kind": "TEST"}, True, False),
    (PAPER_PLAN.replace("Stop: 44500\n", ""), {"message_kind": "TEST"}, True, False),
    ("Synthetic paper trade signal • QA lab only", {"message_kind": "TEST"}, True, False),
    (PAPER_PLAN, {**MODEL_READING, "message_kind": "TEST"}, True, False),
    (PAPER_PLAN, {"error": "Could not recognize a valid signal"}, True, False),
    (PAPER_PLAN, {**MODEL_READING, "entry": "maybe 45000"}, True, False),
    (PAPER_PLAN, {**MODEL_READING, "signal_count": 2}, True, False),
])
def test_paper_format_uses_the_existing_reader_and_private_receipt_only(
    db_session, monkeypatch, model_service, caplog, text, model_output, verified, stages,
):
    llm_parser, request, parse_trade_text = model_service
    owner = UserRepository(db_session).find_or_create(telegram_id=12340, first_name="Private fixture")
    published = datetime(2025, 1, 1, tzinfo=timezone.utc)
    source = Chat(-10012340, "channel", title="Fixture")
    message = SimpleNamespace(
        chat_id=owner.telegram_user_id, message_id=88, text=text, caption=None, date=published, edit_date=None,
        reply_to_message=None, photo=None, forward_origin=MessageOriginChannel(published, source, 87) if verified else None,
        reply_text=AsyncMock(), from_user=SimpleNamespace(id=owner.telegram_user_id),
    )
    if stages == "photo":
        from capitalguard.application.services.historical_ai_routing import ImageDecision

        message.photo = [SimpleNamespace(file_id="fixture-photo", file_unique_id="fixture-unique", width=20, height=20)]
        monkeypatch.setattr(handler, "route_image", AsyncMock(return_value=ImageDecision(
            "NON_SIGNAL", False, None, "AI_NO_SIGNAL",
        )))
    expected_context = verified and stages != "photo"
    update = SimpleNamespace(message=message, effective_chat=SimpleNamespace(type="private"))
    context = SimpleNamespace(user_data={})
    async def model_provider(_url, _headers, payload):
        prompt, source_message = payload["messages"]
        assert _original_or_reader_note(source_message["content"], text)  # never rewrite, remove or hide the synthetic/lab label
        scoped = "Use these rules to resolve SIGNAL versus TEST here" in prompt["content"]
        assert scoped is expected_context
        # Model boundary fixture, not a claim about real provider accuracy. The existing downstream classifier
        # must hold on TEST even if all the numbers are present. Only the model's own SIGNAL is eligible.
        response = model_output
        envelope = {"choices": [{"message": {"content": json.dumps(response)}}]}
        return True, envelope, 200, None, None, {}

    transport = AsyncMock(side_effect=model_provider)
    monkeypatch.setattr(llm_parser, "_post_with_retries", transport)
    monkeypatch.setattr(llm_parser, "router_enabled", lambda: True)
    monkeypatch.setenv("AI_SERVICE_URL", "https://fixture.test")
    monkeypatch.setenv("AI_SERVICE_SHARED_SECRET", "test-shared-secret-forward-paper-20261227")
    monkeypatch.setattr(handler, "single_truth_live", lambda: False)
    monkeypatch.setattr(handler, "defer_empty_read", AsyncMock(return_value=False))
    monkeypatch.setattr(handler, "verdict_already_sent", lambda *_: False)
    monkeypatch.setattr(handler, "mark_retry_done", lambda *_: None)
    queue = AsyncMock()
    monkeypatch.setattr(handler, "_queue_direct_intake_result", queue)
    monkeypatch.setattr(handler, "queue_telegram_after_commit", lambda *_: False)
    editor = AsyncMock()
    monkeypatch.setattr(handler, "_open_forward_editor", editor)
    market_entry = AsyncMock(return_value={"price": "45000", "asset": "BTCUSDT"})
    market_snapshot = AsyncMock(return_value=None)
    monkeypatch.setattr(handler, "market_entry_price_waiting", market_entry)
    monkeypatch.setattr(handler.PriceService, "get_cached_price", market_snapshot)
    stage = handler.FrictionlessIngestionService.stage_owned_direct_intake
    staged_payloads = []

    def stage_spy(service, *args, **kwargs):
        staged_payloads.append(kwargs["parsed_payload"])
        return stage(service, *args, **kwargs)

    monkeypatch.setattr(handler.FrictionlessIngestionService, "stage_owned_direct_intake", stage_spy)

    # Keep the real bot HTTP request builder and AI-service request model/handler; fake only the two network legs.
    async def ai_endpoint(_url, *, json, timeout, headers=None, **kwargs):
        assert headers == {"X-AI-Service-Key": "test-shared-secret-forward-paper-20261227"}
        assert json.get("ai_only") is True
        assert json.get("direct_historical_text", False) is expected_context
        reply = await parse_trade_text(request(**json))
        return SimpleNamespace(status_code=200, json=lambda: reply.model_dump(mode="json"))

    import httpx

    class OfflineClient:
        async def __aenter__(self):
            return SimpleNamespace(post=ai_endpoint)

        async def __aexit__(self, *_):
            pass

    monkeypatch.setattr(httpx, "AsyncClient", OfflineClient)
    core = unwrap(handler.direct_historical_forward_handler)

    async def run_core():
        token = handler.RETRY_STATE.set({"job_id": 700, "attempts": 2} if stages == "scheduled" else None)
        try:
            await core(update, context, db_session, owner)
        finally:
            handler.RETRY_STATE.reset(token)

    with caplog.at_level(logging.INFO, logger="uvicorn.error.capitalguard.forward_diagnostic"):
        if stages == "rollback":
            from capitalguard.infrastructure.db import uow

            update.effective_message = message
            update.effective_user = None
            monkeypatch.setattr(uow, "SessionScoped", Mock(return_value=db_session))
            monkeypatch.setattr(db_session, "commit", Mock(side_effect=RuntimeError("fixture commit failure")))
            monkeypatch.setattr(handler, "queue_telegram_after_commit", uow.queue_telegram_after_commit)
            with pytest.raises(RuntimeError, match="fixture commit failure"):
                asyncio.run(uow.uow_transaction(core)(update, context, db_session=db_session, db_user=owner))
        else:
            asyncio.run(run_core())
            if stages is True:
                assert len(staged_payloads) == 1
                asyncio.run(run_core())  # real duplicate receiver/receipt guard; no second presentation/token
    trace = [r.getMessage() for r in caplog.records if r.name == "uvicorn.error.capitalguard.forward_diagnostic"]
    assert all("BTCUSDT" not in row and str(source.id) not in row for row in trace)
    assert transport.await_count >= 1
    contents = [call.args[2]["messages"][1]["content"] for call in transport.await_args_list]
    assert text in contents  # the first ask is the original verbatim
    assert all(_original_or_reader_note(content, text) for content in contents)
    market_entry.assert_not_awaited()  # the original pre-entry source hold continues to prevent lookups
    market_snapshot.assert_not_awaited()  # this is an old forward, not a recent live snapshot
    if stages == "rollback":
        assert db_session.scalar(select(HistoricalForwardReceipt)) is None
        assert not trace
        queue.assert_not_awaited()
        message.reply_text.assert_awaited_once()
        assert "مرجع التشخيص" not in message.reply_text.await_args.args[0]
    elif stages == "pending":
        receipt = db_session.scalar(select(HistoricalForwardReceipt))
        assert receipt is not None and receipt.validation_status == "STAGED"
        assert "entry" not in receipt.metadata_json["decision_reading"]
        assert receipt.metadata_json["decision_reading"]["targets"][0]["pct_observed"] is False
        assert receipt.metadata_json["semantic_projection"]["status"] != "SUCCESS"
        assert staged_payloads[0]["entry"] is None
        assert staged_payloads[0]["targets"][0]["pct_observed"] is False
        assert "forward_diagnostic_ref" not in receipt.metadata_json and not trace
    elif stages is True:
        assert staged_payloads[0]["targets"][0]["pct_observed"] is False  # no stage eligibility change
        receipt = db_session.scalar(select(HistoricalForwardReceipt))
        assert receipt is not None and receipt.source_chat_id == source.id and receipt.source_message_id == 87
        assert receipt.validation_status == "STAGED" and receipt.raw_text == text
        reading = receipt.metadata_json["decision_reading"]
        assert reading["asset"] == "BTCUSDT" and reading["side"] == "LONG"
        assert str(reading["entry"]) == "45000" and str(reading["stop_loss"]) == "44500"
        target, = reading["targets"]
        assert str(target["price"]) == "46000" and target["close_percent"] == 100
        assert target["pct_observed"] is False  # 19:52: local evidence never upgrades a share
        assert receipt.metadata_json["historical_preview"]["source_verification"] == "VERIFIED_PROVENANCE"
        projection = receipt.metadata_json["semantic_projection"]
        assert projection["status"] == "SUCCESS", json.dumps(projection, ensure_ascii=False)
        assert projection["market_resolution"]["value"] == "SPOT"
        assert projection["market_resolution"]["source"] == "EXPLICIT"
        assert receipt.metadata_json["ai_routing"]["resolution"] == "RESOLVED", receipt.metadata_json["ai_routing"]
        queue.assert_awaited_once()  # existing history workflow only; the test does not press any confirmation
        assert "forward_diagnostic_ref" not in receipt.metadata_json and not trace
        message.reply_text.assert_not_awaited()
    else:
        assert db_session.scalar(select(HistoricalForwardReceipt)) is None
        queue.assert_not_called()
        assert not staged_payloads
        if verified:
            message.reply_text.assert_awaited_once()
            reply = message.reply_text.await_args
            assert reply.kwargs["reply_parameters"].message_id == message.message_id
            if stages == "scheduled":
                assert "مرجع التشخيص" not in reply.args[0] and not trace
            elif stages == "photo":
                assert len(trace) == 1 and "reason=IMAGE_READER_REFUSAL_AI_NO_SIGNAL" in trace[0]
                assert "text=NON_SIGNAL/AI_NON_TRADE_TEST image=NON_SIGNAL/AI_NO_SIGNAL" in trace[0]
            else:
                ref = reply.args[0].rsplit(" ", 1)[-1]
                assert re.fullmatch(r"[a-f0-9]{32}", ref)
                assert len(trace) == 1 and (f"ref={ref} reason=TEXT_READER_REFUSAL_" in trace[0] or f"ref={ref} reason=TEXT_NO_SIGNAL_SUSPECT" in trace[0])
                if model_output.get("message_kind") == "TEST" and model_output.get("entry"):
                    assert "TEXT_READER_REFUSAL_AI_NON_TRADE_TEST" in trace[0]
                if "error" in model_output:
                    assert ("TEXT_READER_REFUSAL_AI_NO_SIGNAL" in trace[0] or "TEXT_NO_SIGNAL_SUSPECT" in trace[0])
        else:
            # No verifiable channel origin and a complete reading: shown as
            # a reading only -- never staged, replayed or executed, and no
            # editor (that opens only for missing/conflicting values).
            editor.assert_not_awaited()
            message.reply_text.assert_awaited_once()
            reply = message.reply_text.await_args.args[0]
            assert "بلا مصدر قناة موثّق" in reply and "BTCUSDT" in reply
            assert "لم تُحفظ كتوصية ولم تُنفّذ" in reply
    for table in (Recommendation, HistoricalReplayRun, PublicationDelivery):
        assert db_session.scalar(select(table)) is None


@pytest.mark.parametrize("rows,price,share,observed", [
    ("TP1: 46000 (100%)", 46000, 100, False),  # unobserved in reading: never locally upgraded
    ("TP1: 46000", 46000, 100, False),
    ("TP1: 46000\nConfidence: 100%", 46000, 100, False),
    ("TP1: 46000\n100% each", 46000, 100, False),
    ("TP1: 46000 (+100%)", 46000, 100, False),
    ("TP1: 46000 (100%) (20%)", 46000, 100, False),
    ("TP2: 46000 (100%)", 46000, 100, False),
    ("TP1: 46000 (100%)\nTP2: 47000", 46000, 100, False),
    ("TP1: 46000 (100%)\nTP1: 46000 (100%)", 46000, 100, False),
    ("TP1: 46001 (100%)", 46000, 100, False),
    ("TP1: 46000 (99%)", 46000, 100, False),
    ("TP1: 46000 (100%)", 46000, 0, False),
])
def test_full_share_requires_matching_source_price_index_and_weight(rows, price, share, observed):
    from capitalguard.application.services.historical_structured_review import single_full_target_share_is_stated

    targets = [{"price": price, "close_percent": share, "pct_observed": False}]
    assert single_full_target_share_is_stated(rows, targets) is observed
    assert targets == [{"price": price, "close_percent": share, "pct_observed": False}]


def test_original_text_preview_keeps_shared_reader_allocation_unchanged(monkeypatch, model_service):
    from capitalguard.application.services import historical_ai_routing, historical_single_truth
    from capitalguard.interfaces.telegram import text_signal_handler

    llm_parser, request, parse_trade_text = model_service

    async def provider(_url, _headers, payload):
        content = payload["messages"][1]["content"]
        assert _original_or_reader_note(content, PAPER_PLAN)
        assert payload["messages"] == llm_parser._build_openai_payload(content)["messages"]
        envelope = {"choices": [{"message": {"content": json.dumps(MODEL_READING)}}]}
        return True, envelope, 200, None, None, {}

    monkeypatch.setattr(llm_parser, "_post_with_retries", provider)
    monkeypatch.setattr(llm_parser, "router_enabled", lambda: True)

    def client(_url, _actor, **context):
        assert context == {"ai_only": True}

        async def reader(text):
            assert _original_or_reader_note(text, PAPER_PLAN)
            reply = await parse_trade_text(request(user_id=1, text=text, **context))
            return reply.model_dump(mode="json")

        return reader

    monkeypatch.setenv("AI_SERVICE_URL", "https://fixture.test")
    monkeypatch.setattr(historical_single_truth, "single_truth_live", lambda: False)
    monkeypatch.setattr(historical_ai_routing, "make_http_ai_call", client)
    price_lookup = AsyncMock()
    monkeypatch.setattr(text_signal_handler, "_resolve_market_entry", price_lookup)
    preview = asyncio.run(text_signal_handler.build_preview_from_text(PAPER_PLAN, 1, 2, None))
    assert preview["targets"][0]["close_percent"] == 100
    assert preview["targets"][0]["pct_observed"] is False
    price_lookup.assert_not_awaited()
