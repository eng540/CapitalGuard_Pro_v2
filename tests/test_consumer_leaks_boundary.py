"""Consumer-reachable raw exception text: forwarding replay item, legacy publish
report, Telegram handler messages. SECRET negative controls."""
import logging
import types

import pytest

SECRET = "s3cr3t-consumer-leak-DO-NOT-LEAK-2e8f"


def _seed_ai_reading(db_session, batch_receipt_revision, text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures"):
    """Attach the AI reading that is the record (local interpreters abolished
    2026-12-22 19:52): without it the projection is INCOMPLETE and the item
    correctly stays REVIEW_REQUIRED before any replay."""
    from capitalguard.application.services.historical_ai_routing_record import raw_text_sha256
    from capitalguard.application.services.historical_semantic_materialization_service import (
        HistoricalSemanticMaterializationService)
    _batch, receipt, revision = batch_receipt_revision
    reading = {"side": "LONG", "asset": "BTCUSDT", "entry": "100", "stop_loss": "90",
               "market": "FUTURES",
               "targets": [{"price": "110", "pct_observed": True, "close_percent": 100.0}]}
    record = {"mode": "AI_FIRST", "outcome": "AI_PARSED", "final_reading": reading,
              "raw_text_sha256": raw_text_sha256(text),
              "contract": {"fields": {k: {"status": "EXTRACTED", "value": reading.get(k)}
                                      for k in ("side", "asset", "entry", "stop_loss")},
                           "missing": [], "conflicting": []},
              "gate": {"applied": False, "unverified": []}}
    receipt.metadata_json = {**(receipt.metadata_json or {}),
                             "ai_routing": record, "decision_reading": reading}
    db_session.flush()
    projection = HistoricalSemanticMaterializationService().materialize_revision(
        db_session, revision_id=revision.id, default_market="FUTURES")
    assert projection["status"] == "SUCCESS", projection


def _clean(caplog):
    for r in caplog.records:
        assert SECRET not in r.getMessage()
        if r.name.startswith("capitalguard"):
            assert r.exc_info is None


def test_forwarding_replay_failure_item_has_no_raw_exception_text(db_session, caplog):
    from datetime import timedelta
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
    from tests.test_historical_forwarding_auto_progression import SOURCE_TIME, FakeProvider, _auto_batch

    batch, receipt, revision, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
    _seed_ai_reading(db_session, (batch, receipt, revision))
    with caplog.at_level(logging.DEBUG):
        res = HistoricalForwardingService().auto_progress_canonical_batch(
            db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10),
            limit=3, provider=FakeProvider(error=RuntimeError(SECRET)))
    item = res["items"][0]
    assert item["status"] == "REPLAY_FAILED"
    assert item["error_type"] == "RuntimeError"
    assert "G5 evidence was preserved" in item["reason"]
    assert SECRET not in str(res)
    _clean(caplog)


async def _drive_handler(monkeypatch, name, caplog):
    from capitalguard.interfaces.telegram import conversation_handlers as ch

    sent = []

    async def fake_edit(query, text=None, **k):
        sent.append(text)

    async def no_timeout(*a, **k):
        return False

    class _Boom:
        @staticmethod
        def parse(data):
            raise RuntimeError(SECRET)

    monkeypatch.setattr(ch, "safe_edit_message", fake_edit)
    monkeypatch.setattr(ch, "handle_timeout", no_timeout)
    monkeypatch.setattr(ch, "update_creation_activity", lambda c: None)
    monkeypatch.setattr(ch, "clean_creation_state", lambda c: None)
    monkeypatch.setattr(ch, "CallbackBuilder", _Boom)

    async def _answer(*a, **k):
        return None

    query = types.SimpleNamespace(data="x", answer=_answer)
    update = types.SimpleNamespace(callback_query=query)
    context = types.SimpleNamespace(user_data={ch.DRAFT_KEY: {"token": "t" * 20}})
    with caplog.at_level(logging.DEBUG):
        fn = getattr(ch, name)
        while hasattr(fn, "__wrapped__"):
            fn = fn.__wrapped__
        await fn(update, context, db_session=None, db_user=None)
    return sent


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["review_handler", "channel_picker_handler"])
async def test_telegram_handler_unexpected_error_is_static(monkeypatch, caplog, name):
    sent = await _drive_handler(monkeypatch, name, caplog)
    assert sent and all(SECRET not in (t or "") for t in sent)
    _clean(caplog)
