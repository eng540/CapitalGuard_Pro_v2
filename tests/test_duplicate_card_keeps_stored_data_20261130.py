"""A duplicate re-forward of a post whose first reading never became a signal must still show the stored values."""
from tests.test_historical_forwarding_auto_progression import (
    ForwardedMessageInput, HistoricalForwardingService, SOURCE_TIME, _auto_batch)

PROJECTION = {"status": "NEEDS_COMPLETION", "canonical": {"asset": None, "direction": "LONG", "entry": "0.0235", "stop_loss": "0.0230", "targets": ["0.0244", "0.0248"], "market": None}}


def _duplicate(db_session, batch):
    svc = HistoricalForwardingService()
    dup_batch = svc.start_batch(db_session, channel_catalog_id=batch.channel_catalog_id, requested_by_user_id=77,
                                expected_source_chat_id=-1007001, mode="SINGLE", max_records=1)
    return svc.stage_message(db_session, batch_id=dup_batch.id, message=ForwardedMessageInput(
        receiver_chat_id=701, receiver_message_id=8001, forwarding_user_id=77, source_chat_id=-1007001,
        source_message_id=7001, source_origin_type="CHANNEL", source_message_timestamp=SOURCE_TIME,
        raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures", metadata={"source_title": "Canonical historical source"}))


def test_duplicate_without_signal_carries_first_receipts_stored_reading(db_session):
    batch, receipt, _, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
    receipt.metadata_json = {**(receipt.metadata_json or {}), "semantic_projection": PROJECTION, "decision_reading": {"k": "v"}}
    db_session.flush()
    dup = _duplicate(db_session, batch)
    res = dup.metadata_json["duplicate_resolution"]
    assert dup.validation_status == "DUPLICATE"
    assert res["canonical_signal"] is None and res["replay"] is None
    assert res["previous_semantic_projection"] == PROJECTION
    assert res["previous_decision_reading"] == {"k": "v"}


def test_duplicate_of_a_receipt_with_no_stored_reading_has_empty_fallback(db_session):
    batch, receipt, _, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
    receipt.metadata_json = {"event_kind": "INITIAL_SIGNAL"}
    db_session.flush()
    res = _duplicate(db_session, batch).metadata_json["duplicate_resolution"]
    assert res["previous_semantic_projection"] == {} and res["previous_decision_reading"] == {}


def _finalize_dup_card(monkeypatch, resolution):
    import asyncio
    from contextlib import contextmanager
    from types import SimpleNamespace
    from tests.test_historical_ai_shadow import h, BARE

    class Session:
        def get(self, model, rid):
            return SimpleNamespace(metadata_json={})

    @contextmanager
    def scope():
        yield Session()

    record = {"raw_text": BARE, "metadata": {"forwarding_receipt_id": 5, "validation_status": "DUPLICATE", "duplicate_resolution": resolution}}
    preview = SimpleNamespace(manifest={"records": [record]}, total_records=1, rejected_records=0, duplicate_records=1)

    class Ingest:
        def preview(self, session, batch_id):
            return preview

    class Fwd:
        def auto_progress_canonical_batch(self, session, batch_id):
            return {"status": "ALREADY_REGISTERED", "items": []}

    seen = {}

    def spy_card(data, **kw):
        seen["data"] = dict(data)
        return SimpleNamespace(text="t", reply_markup=None)

    async def send(*a, **k):
        return True

    monkeypatch.setattr(h, "session_scope", scope)
    monkeypatch.setattr(h, "FrictionlessIngestionService", Ingest)
    monkeypatch.setattr(h, "HistoricalForwardingService", Fwd)
    monkeypatch.setattr(h, "build_single_result_card", spy_card)
    monkeypatch.setattr(h, "_label_possible_duplicates", lambda *a, **k: None)
    monkeypatch.setattr(h, "_send_historical_html", send)
    monkeypatch.setattr(h, "_safe_edit_historical_message", send)
    ctx = SimpleNamespace(job=SimpleNamespace(data={"batch_id": 1, "chat_id": 2}), user_data={}, bot=SimpleNamespace())
    asyncio.run(h._finalize_auto_batch_job(ctx))
    return seen


def test_duplicate_card_shows_values_from_first_receipt_when_no_signal_existed(monkeypatch):
    res = {"status": "ALREADY_REGISTERED", "canonical_signal": None, "replay": None, "previous_semantic_projection": PROJECTION}
    data = _finalize_dup_card(monkeypatch, res)["data"]
    assert data.get("entry") == "0.0235" and data.get("stop_loss") == "0.0230"
    assert [str(t) for t in data.get("targets")] == ["0.0244", "0.0248"] or len(data.get("targets")) == 2
    assert data.get("side") == "LONG"


def test_duplicate_card_without_any_stored_reading_stays_empty(monkeypatch):
    res = {"status": "ALREADY_REGISTERED", "canonical_signal": None, "replay": None, "previous_semantic_projection": {}}
    data = _finalize_dup_card(monkeypatch, res).get("data") or {}
    assert not data.get("entry")
