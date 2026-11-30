"""Reviewer gate A: the REAL auto_progress_canonical_batch / semantic gate with single-truth records.

An AMBIGUOUS (needs_review) and an INCOMPLETE single-truth record must produce no HistoricalSignal, no Recommendation
and no replay; a clean READ record must still progress. This replaces the earlier projection-only (circular) test."""
from datetime import timedelta

from sqlalchemy import select

from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
from capitalguard.infrastructure.db.models import (
    HistoricalForwardReceipt,
    HistoricalReplayRun,
    HistoricalSignal,
    Recommendation,
)

from tests.test_historical_forwarding_auto_progression import (
    SOURCE_TIME,
    FakeProvider,
    _auto_batch,
    _candles,
)

RAW = "#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures"


def _record(reading, needs_review, reasons=()):
    return {
        "mode": "SINGLE_TRUTH",
        "needs_review": needs_review,
        "attempts": 1,
        "status": "READ" if not needs_review else "NEEDS_REVIEW",
        "reasons": [{"code": c, "field": f} for c, f in reasons],
        "reading": reading,
        "entry_note": None,
        "side_source": "STATED",
        "entry_kind": "SINGLE",
        "entries": [{"price": reading.get("entry"), "price_to": None, "pct": None}],
    }


CLEAN_READING = {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "90", "targets": ["110"],
                 "market": "FUTURES", "entry_high": None, "leverage": None}
INCOMPLETE_READING = dict(CLEAN_READING, stop_loss=None)


def _batch_with_record(db_session, record):
    batch, receipt, revision, projection = _auto_batch(db_session, raw_text=RAW)
    receipt.metadata_json = {**(receipt.metadata_json or {}), "ai_routing": record}
    db_session.flush()
    # re-materialize so the projection is rebuilt with the stored record (the handler stores it BEFORE materialization)
    from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService
    projection = HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=revision.id)
    db_session.flush()
    return batch, receipt, revision, projection


def _run(db_session, batch):
    return HistoricalForwardingService().auto_progress_canonical_batch(
        db_session,
        batch_id=batch.id,
        replay_end=SOURCE_TIME + timedelta(minutes=10),
        limit=3,
        provider=FakeProvider(_candles(high=111)),
    )


def test_ambiguous_needs_review_record_never_reaches_signal_recommendation_or_replay(db_session):
    record = _record(CLEAN_READING, True, reasons=(("SIDE_INFERRED", "side"),))
    batch, receipt, _, projection = _batch_with_record(db_session, record)
    assert projection["status"] == "AMBIGUOUS"
    result = _run(db_session, batch)
    assert result["progressed"] == 0 and result["review_required"] == 1
    assert result["items"][0]["status"] == "REVIEW_REQUIRED"
    assert db_session.execute(select(HistoricalSignal)).scalars().all() == []
    assert db_session.execute(select(Recommendation)).scalars().all() == []
    assert db_session.execute(select(HistoricalReplayRun)).scalars().all() == []
    assert receipt.validation_status == "STAGED"


def test_incomplete_record_never_reaches_signal_recommendation_or_replay(db_session):
    record = _record(INCOMPLETE_READING, True, reasons=(("MISSING", "stop_loss"),))
    batch, receipt, _, projection = _batch_with_record(db_session, record)
    assert projection["status"] == "INCOMPLETE" and "stop_loss" in (projection.get("missing_fields") or [])
    result = _run(db_session, batch)
    assert result["progressed"] == 0 and result["review_required"] == 1
    assert db_session.execute(select(HistoricalSignal)).scalars().all() == []
    assert db_session.execute(select(Recommendation)).scalars().all() == []
    assert db_session.execute(select(HistoricalReplayRun)).scalars().all() == []
    assert receipt.validation_status == "STAGED"


def test_clean_read_record_still_progresses_and_replays(db_session):
    record = _record(CLEAN_READING, False)
    batch, receipt, _, projection = _batch_with_record(db_session, record)
    assert projection["status"] == "SUCCESS"
    assert projection["canonical"]["entry"] == "100" and projection["canonical"]["stop_loss"] == "90"
    result = _run(db_session, batch)
    assert result["progressed"] == 1 and result["failed"] == 0
    assert result["items"][0]["replay_status"] == "COMPLETED"
    assert len(db_session.execute(select(HistoricalSignal)).scalars().all()) == 1
    assert len(db_session.execute(select(HistoricalReplayRun)).scalars().all()) == 1
    assert db_session.execute(select(Recommendation)).scalars().all() == []


def test_materialized_and_replayed_values_follow_ai_not_regex_candidates(db_session):
    # Regex sees entry 100 and TP1 110; the validated AI reading selects the other explicitly present prices.
    # This test deliberately bypasses the reader to isolate the downstream value-source contract.
    reading = dict(CLEAN_READING, entry="101", targets=["115"])
    batch, receipt, revision, _ = _auto_batch(db_session, raw_text=RAW + " alternate entry 101 target 115")
    receipt.metadata_json = {**(receipt.metadata_json or {}), "ai_routing": _record(reading, False)}
    db_session.flush()
    from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService
    projection = HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=revision.id)
    assert projection["status"] == "SUCCESS" and projection["canonical"]["entry"] == "101"
    result = _run(db_session, batch)
    assert result["progressed"] == 1
    signal = db_session.execute(select(HistoricalSignal)).scalar_one()
    assert str(signal.entry).startswith("101") and str(signal.stop_loss).startswith("90")
    assert [str(t["price"]) for t in signal.targets] == ["115"]
    run = db_session.execute(select(HistoricalReplayRun)).scalar_one()
    assert run.signal_id == signal.id
    assert result["items"][0]["replay_status"] != "COMPLETED"  # candles high 111 cannot hit AI target 115
    assert db_session.execute(select(Recommendation)).scalars().all() == []
