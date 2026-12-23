"""Live defect repro (items 19/20): a re-forward of an already simulated post, or a batch whose receipts were ingested by an earlier pass
without a stored summary, gets its progress item from the DUPLICATE path / _item_from_db of auto_progress_canonical_batch. Those items
carry the run id but not the run's coverage end or signal id, so the Follow offer stored coverage_end=None and the press adopted nothing
and said nothing. Real batch, receipts, run row and writer; the chain is auto_progress_canonical_batch -> progress item ->
_watch_offer_for_single_card -> stored on the batch -> _watch_press. Only the Telegram query object and the service getter are stand-ins."""
import asyncio
from datetime import datetime, timedelta, timezone

from tests.test_duplicate_card_keeps_stored_data_20261130 import _duplicate, _seed_ai_reading
from tests.test_historical_forwarding_auto_progression import (FakeProvider, HistoricalForwardingService, SOURCE_TIME, _auto_batch, _candles)
from tests.test_watch_button_historical_card_20261208 import READING, T0, _batch
from tests.test_follow_adopts_run_20261208 import _press
from tests.test_p1_unified_activation_20261206 import _analyst  # noqa: F401
from capitalguard.interfaces.telegram import historical_forwarding_handler as h
from capitalguard.application.services.historical_market_replay_service import MarketCandle
from tests.test_g6_annual_macro_replay import AdaptiveFakeProvider
from decimal import Decimal

TEXT = "#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures"
END = SOURCE_TIME + timedelta(minutes=10)


def _minutes(start, end):
    """1m candles [start, end): the live provider shape (daily + minute-day adapters), so the run goes through the hybrid path that
    produced runs 592/593: a post inside the day-zero window, no daily chunk."""
    n = int((end - start).total_seconds() // 60)
    return [MarketCandle(asset="BTCUSDT", market="Futures", open_time=start + timedelta(minutes=i), open=Decimal("100"), high=Decimal("105"),
                         low=Decimal("99"), close=Decimal("100"), volume=Decimal("1"), data_source="FAKE") for i in range(n)]


def _hybrid(start, end):
    return AdaptiveFakeProvider([], _minutes(start, end))


def _progressed(db_session, source_time=SOURCE_TIME, end=END):
    batch, receipt, revision, _ = _auto_batch(db_session, raw_text=TEXT, source_time=source_time)
    # Current contract (local interpreters abolished 2026-12-22 19:52 Aden):
    # only the stored AI reading is consumed, never a local parse.
    _seed_ai_reading(db_session, receipt, revision)
    svc = HistoricalForwardingService()
    svc.auto_progress_canonical_batch(db_session, batch_id=batch.id, replay_end=end, limit=3, provider=_hybrid(source_time, end))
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
    q = _press(monkeypatch, db_session, user, b.id, card_text="CARD")
    assert q.message.reply_text.await_count == 1
    db_session.flush()
    db_session.refresh(b)
    out["text"] = q.message.reply_text.await_args_list[0].args[0]
    result = (b.metadata_json or {}).get("watch_result") or {}
    result["_text"] = out["text"]
    return offer, result


def _pinned(offer, result):
    """The run's end is stored verbatim; this run ended long before the press, so the gap is PARTIAL: no marker, and the text says so.
    On main 7e60bcef the same chain gave gap NO_RUN and a silent text."""
    assert offer["run"]["coverage_end"] == (END - timedelta(minutes=1)).replace(tzinfo=None).isoformat()   # the last observed minute
    assert result["gap"] == "PARTIAL" and result["boundary"] is None and result["trade_id"] == 1
    assert "من الآن" in result["_text"] and result["_text"].count("\n") >= 1


def test_duplicate_path_item_chain_ends_in_a_run_with_an_end_and_never_in_a_silent_no_run(db_session, monkeypatch):
    svc, batch, _ = _progressed(db_session)
    dup = _duplicate(db_session, batch)
    item = (svc.auto_progress_canonical_batch(db_session, batch_id=dup.batch_id, replay_end=END, limit=3,
                                              provider=_hybrid(SOURCE_TIME, END)).get("items") or [None])[0]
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
                                              provider=_hybrid(SOURCE_TIME, END)).get("items") or [None])[0]
    assert item is not None and item.get("recovered_from_db") is True, item
    assert not item.get("coverage_end")                                       # the defect: _item_from_db has no coverage end
    offer, result = _chain(db_session, monkeypatch, item, 886002)
    assert offer["run"]["coverage_end"] is not None
    _pinned(offer, result)


def test_near_end_chain_through_the_real_hybrid_replay_is_adopted_and_fresh(db_session, monkeypatch):
    """A post a few minutes old, replayed to the current minute: the stored run has the last observed minute as its end, so the press
    adopts it as the marker (FRESH, open) instead of NO_RUN. Real replay service, real run row, nothing written by hand."""
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)          # a fixed clock: a wall clock near UTC midnight changes the day path
    real_adopt = h._adopt_run_boundary

    async def _adopt_at_fixed_now(*a, **k):
        k.setdefault("now", now + timedelta(seconds=30))
        return await real_adopt(*a, **k)
    monkeypatch.setattr(h, "_adopt_run_boundary", _adopt_at_fixed_now)
    start = now - timedelta(minutes=5)
    svc, batch, _ = _progressed(db_session, source_time=start, end=now)
    dup = _duplicate(db_session, batch)
    item = (svc.auto_progress_canonical_batch(db_session, batch_id=dup.batch_id, replay_end=now, limit=3,
                                              provider=_hybrid(start, now)).get("items") or [None])[0]
    assert item is not None and item.get("duplicate") is True and not item.get("coverage_end")
    offer, result = _chain(db_session, monkeypatch, item, 886003)
    last = (now - timedelta(minutes=1)).replace(tzinfo=None)
    assert offer["run"]["coverage_end"] == last.isoformat()
    assert result["gap"] == "FRESH" and result["boundary"].startswith(last.isoformat()[:16])
    assert "من الآن" not in result["_text"]


def _stored_run_chain(db_session, monkeypatch, uid, **changes):
    from capitalguard.infrastructure.db.models import HistoricalReplayRun
    svc, batch, _ = _progressed(db_session)
    dup = _duplicate(db_session, batch)
    item = (svc.auto_progress_canonical_batch(db_session, batch_id=dup.batch_id, replay_end=END, limit=3,
                                              provider=_hybrid(SOURCE_TIME, END)).get("items") or [None])[0]
    run = db_session.get(HistoricalReplayRun, item["replay_run_id"])
    assert run.actual_end is not None                                          # the real writer filled it
    for key, value in changes.items():
        setattr(run, key, value)
    db_session.flush()
    return _chain(db_session, monkeypatch, item, uid)


def test_a_gapped_stored_run_is_not_adopted_and_the_press_warns(db_session, monkeypatch):
    offer, result = _stored_run_chain(db_session, monkeypatch, 886004, coverage_status="GAPPED")
    assert offer["run"]["coverage_end"] is None and result["gap"] == "NO_RUN" and result["boundary"] is None and "\n" in result["_text"]


def test_a_stored_run_with_ratio_below_one_is_not_adopted(db_session, monkeypatch):
    offer, result = _stored_run_chain(db_session, monkeypatch, 886005, coverage_ratio=0.9)
    assert offer["run"]["coverage_end"] is None and result["gap"] == "NO_RUN"


def test_partial_window_at_ratio_one_is_still_adopted(db_session, monkeypatch):
    """A minute-grid off-by-one, not missing data: it alone is not a barrier."""
    offer, result = _stored_run_chain(db_session, monkeypatch, 886006, coverage_status="PARTIAL_WINDOW", coverage_ratio=1.0)
    assert offer["run"]["coverage_end"] is not None and result["gap"] == "PARTIAL"


def _fresh_item(**kw):
    """What the fresh-simulation branch of auto_progress_canonical_batch puts in the item (coverage_end already present)."""
    return {"signal_id": 5, "replay_run_id": 9, "coverage_end": "2025-01-01T12:09:00", "lifecycle_status": "ACTIVE_POSITION",
            "coverage_status": "FULL", "coverage_ratio": 1.0, **kw}


def test_fresh_item_with_ratio_below_one_is_not_adopted(db_session):
    assert h._run_for_offer(db_session, _fresh_item(coverage_ratio=0.9))["coverage_end"] is None


def test_fresh_item_with_gapped_or_unavailable_coverage_is_not_adopted(db_session):
    assert h._run_for_offer(db_session, _fresh_item(coverage_status="GAPPED"))["coverage_end"] is None
    assert h._run_for_offer(db_session, _fresh_item(coverage_status="UNAVAILABLE"))["coverage_end"] is None


def test_fresh_item_with_full_coverage_or_partial_window_at_ratio_one_keeps_its_end(db_session):
    assert h._run_for_offer(db_session, _fresh_item())["coverage_end"] == "2025-01-01T12:09:00"
    assert h._run_for_offer(db_session, _fresh_item(coverage_status="PARTIAL_WINDOW"))["coverage_end"] == "2025-01-01T12:09:00"
