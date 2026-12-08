"""Live defect repro (items 19/20): a re-forward of an already simulated post, or a batch whose receipts were ingested by an earlier pass
without a stored summary, gets its progress item from the DUPLICATE path / _item_from_db of auto_progress_canonical_batch. Those items
carry the run id but not the run's coverage end or signal id, so the Follow offer stored coverage_end=None and the press adopted nothing
and said nothing. Real batch, receipts, run row and writer; the chain is auto_progress_canonical_batch -> progress item ->
_watch_offer_for_single_card -> stored on the batch -> _watch_press. Only the Telegram query object and the service getter are stand-ins."""
import asyncio
from datetime import timedelta

from tests.test_duplicate_card_keeps_stored_data_20261130 import _duplicate
from tests.test_historical_forwarding_auto_progression import (FakeProvider, HistoricalForwardingService, SOURCE_TIME, _auto_batch, _candles)
from tests.test_watch_button_historical_card_20261208 import READING, T0, _batch, _press
from tests.test_p1_unified_activation_20261206 import _analyst  # noqa: F401
from capitalguard.interfaces.telegram import historical_forwarding_handler as h

TEXT = "#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures"
END = SOURCE_TIME + timedelta(minutes=10)


def _progressed(db_session):
    batch, receipt, _, _ = _auto_batch(db_session, raw_text=TEXT)
    svc = HistoricalForwardingService()
    svc.auto_progress_canonical_batch(db_session, batch_id=batch.id, replay_end=END, limit=3, provider=FakeProvider(_candles(high=105)))
    return svc, batch, receipt


def _chain(db_session, monkeypatch, item, uid):
    """progress item -> offer -> stored on a real batch -> the press. Returns (offer, state recorded by the press)."""
    out = {}
    user, _ = _analyst(db_session, uid)
    data = dict(READING)
    data["semantic_status"] = "SUCCESS"
    offer = h._watch_offer_for_single_card(db_session, [(data, {"metadata": {"source_message_timestamp": T0}}, "PARSED")], "Src", progression_item=item)
    assert offer is not None
    b = _batch(db_session, user, offer=offer)
    q = _press(monkeypatch, db_session, user, b.id)
    db_session.flush()
    db_session.refresh(b)
    out["text"] = q.message.reply_text.await_args_list[0].args[0]
    result = (b.metadata_json or {}).get("watch_result") or {}
    result["_text"] = out["text"]
    return offer, result


def _pinned(offer, result):
    """The run's end is stored verbatim; this run ended long before the press, so the gap is PARTIAL: no marker, and the text says so.
    On main 7e60bcef the same chain gave gap NO_RUN and a silent text."""
    assert offer["run"]["coverage_end"] == END.replace(tzinfo=None).isoformat()
    assert result["gap"] == "PARTIAL" and result["boundary"] is None and result["trade_id"] == 1
    assert "من الآن" in result["_text"] and result["_text"].count("\n") >= 1


def test_duplicate_path_item_chain_ends_in_a_run_with_an_end_and_never_in_a_silent_no_run(db_session, monkeypatch):
    svc, batch, _ = _progressed(db_session)
    dup = _duplicate(db_session, batch)
    item = (svc.auto_progress_canonical_batch(db_session, batch_id=dup.batch_id, replay_end=END, limit=3,
                                              provider=FakeProvider(_candles(high=105))).get("items") or [None])[0]
    assert item is not None and item.get("duplicate") is True
    assert not item.get("coverage_end") and not item.get("signal_id")        # the defect, on a real batch
    offer, result = _chain(db_session, monkeypatch, item, 886001)
    assert offer["run"]["coverage_end"] is not None and offer["run"]["signal_id"] is not None
    _pinned(offer, result)


def test_ingested_without_a_stored_summary_chain_ends_in_a_run_with_an_end(db_session, monkeypatch):
    svc, batch, receipt = _progressed(db_session)
    receipt.validation_status = "INGESTED"
    meta = dict(batch.metadata_json or {})
    meta.pop("auto_progression", None)                                        # the summary was not kept
    batch.metadata_json = meta
    db_session.flush()
    item = (svc.auto_progress_canonical_batch(db_session, batch_id=batch.id, replay_end=END, limit=3,
                                              provider=FakeProvider(_candles(high=105))).get("items") or [None])[0]
    assert item is not None and item.get("recovered_from_db") is True, item
    assert not item.get("coverage_end")                                       # the defect: _item_from_db has no coverage end
    offer, result = _chain(db_session, monkeypatch, item, 886002)
    assert offer["run"]["coverage_end"] is not None
    _pinned(offer, result)
