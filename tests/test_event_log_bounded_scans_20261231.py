"""Bounded event-log scans: per-flush/report cost must not grow
with total log size (2026-12-31 live slowness root cause)."""
import threading
import time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.event_log_shadow import (
    EventLogShadowWriter)
from capitalguard.domain.market_event import event_from_payload
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models.event_log import (
    MarketEventBatchHead, MarketEventLog, MarketEventLogAnchor)

SCOPE = ("binance", "Futures", "BTCUSDT")
KEY = "binance:Futures:BTCUSDT"


@pytest.fixture()
def writer(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'eventlog.sqlite'}")
    Base.metadata.create_all(
        engine, tables=[MarketEventLog.__table__,
                        MarketEventBatchHead.__table__,
                        MarketEventLogAnchor.__table__])
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    return EventLogShadowWriter(factory, enabled=True, batch_size=500)


def tick(agg_id, price=100.0, replay=False):
    return {"symbol": "BTCUSDT", "market": "Futures", "price": price,
            "venue_ts": 1798670000000 + agg_id, "agg_id": agg_id,
            "replay": replay}


def events(payloads):
    return [event_from_payload(p, market="Futures", receive_time_ms=1)
            for p in payloads]


def window(agg_id, n):
    return event_from_payload(
        {"symbol": "BTCUSDT", "market": "Futures", "price": 100.0,
         "low": 90.0, "high": 110.0, "close": 100.0,
         "venue_ts": 1798670000000, "venue_ts_end": 1798670001000,
         "agg_id": agg_id, "window": n,
         "legs": [(90.0, 110.0, 100.0, 1798670000000,
                   1798670001000, agg_id, n)]},
        market="Futures", receive_time_ms=1)


def test_covered_intervals_bounded_to_batch_range(writer):
    writer.write_events(events([tick(i) for i in range(1, 2001)]))
    session = writer._session_factory()
    # Only the interval intersecting [1500, 1510] is returned, merged
    # from the stored ticks in that range alone.
    assert writer._covered_intervals(
        session, SCOPE, lo=1500, hi=1510) == [(1500, 1510)]
    assert writer._covered_intervals(
        session, SCOPE, lo=5000, hi=5010) == []


def test_stored_window_above_batch_hi_still_rejects_overlap(writer):
    # A folded window covering 51..100 is stored; exact ticks inside
    # it (batch hi below the window's agg_id) must still be rejected
    # as overlapping covered ids, not written over the window.
    assert writer.write_events([window(100, 50)]) == 1
    assert writer.write_events(events([tick(60), tick(61)])) == 0
    assert writer.report()["out_of_order_rejected"] == 2
    # Ticks after the window land normally.
    assert writer.write_events(events([tick(101)])) == 1


def test_gaps_maintained_incrementally_and_refill_clears(writer):
    writer.write_events(events([tick(1), tick(2)]))
    writer.write_events(events([tick(5)]))
    report = writer.report()
    assert report["open_gaps"] == {KEY: [[3, 4]]}
    writer.write_events(events([tick(3, replay=True)]))
    assert writer.report()["open_gaps"] == {KEY: [[4, 4]]}
    writer.write_events(events([tick(4, replay=True)]))
    report = writer.report()
    assert report["open_gaps"] == {}
    assert report["sequence_gaps"] == 0
    # Extending beyond the covered head names the new gap at once.
    writer.write_events(events([tick(9)]))
    assert writer.report()["open_gaps"] == {KEY: [[6, 8]]}
    # A batch below the covered minimum names its gap too.
    writer.write_events(events([tick(0, replay=True)]))
    assert writer.report()["open_gaps"] == {KEY: [[6, 8]]}
    assert writer.verify_chain(SCOPE)["ok"]


def test_report_never_verifies_synchronously(writer, monkeypatch):
    writer.write_events(events([tick(i) for i in range(1, 51)]))

    def forbidden(scope):
        raise AssertionError("report() must not verify synchronously")

    monkeypatch.setattr(writer, "verify_chain", forbidden)
    started = time.perf_counter()
    report = writer.report()
    assert time.perf_counter() - started < 5.0
    assert "chain_verification" in report
    # Background/explicit cycle still finds tampering and names it.
    session = writer._session_factory()
    row = session.query(MarketEventLog).filter_by(agg_id=10).one()
    row.price = "999"
    session.commit()
    writer.run_chain_verification_once()
    report = writer.report()
    assert any(p.startswith("event_tampered:")
               for p in report["chain_problems"][KEY])
    assert report["chain_verification"]["through_batch_seq"][KEY] >= 1


def test_report_returns_immediately_while_worker_parked_in_chunk(
        writer, monkeypatch):
    # Reviewer 19932: the worker held the same lock report() took
    # to check/start it, across chunk IO and duty-cap sleeps, so a
    # report mid-scan parked the API loop until the scan ended.
    writer.write_events(events([tick(i) for i in range(1, 51)]))
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def parked_chunk(scope):
        calls.append(scope)
        entered.set()
        # Park inside the chunk, as IO/sleep would; bounded so a
        # regression fails instead of hanging the suite.
        release.wait(timeout=30)
        return True

    monkeypatch.setattr(writer, "_verify_chain_chunk", parked_chunk)
    writer.report()  # starts the background worker
    assert entered.wait(timeout=10)
    worker = writer._chain_verify_thread
    assert worker is not None and worker.is_alive()
    started = time.perf_counter()
    report = writer.report()
    elapsed = time.perf_counter() - started
    assert elapsed < 1.0, f"report() blocked {elapsed:.2f}s mid-scan"
    assert report["chain_verification"]["pending"] is True
    # Still exactly one worker: no second scan was started.
    assert writer._chain_verify_thread is worker
    assert len(calls) == 1
    release.set()
    worker.join(timeout=10)
    assert not worker.is_alive()
    assert writer._chain_verify_thread is None


def test_retention_check_never_waits_for_inflight_aggregate(writer):
    writer.write_events(events([tick(1)]))
    session = writer._session_factory()
    fresh = events([tick(2)])
    # Another thread's aggregate is in flight: the check answers
    # from the stale cache plus local bytes instead of waiting on
    # a lock held across that IO.
    writer._retention_refreshing = True
    started = time.perf_counter()
    assert writer._retention_exceeded(session, fresh) is False
    assert time.perf_counter() - started < 1.0
    # Before the first aggregate lands it fails closed, still
    # without waiting.
    writer._retention_cache = None
    assert writer._retention_exceeded(session, fresh) is True
    writer._retention_refreshing = False


def test_chain_verification_cycles_and_clears_repaired_batch(writer):
    writer.write_events(events([tick(1), tick(2)]))
    writer.write_events(events([tick(3)]))
    session = writer._session_factory()
    row = session.query(MarketEventLog).filter_by(agg_id=2).one()
    original = row.price
    row.price = "999"
    session.commit()
    writer.run_chain_verification_once()
    assert writer.report()["chain_problems"]
    row.price = original
    session.commit()
    writer.run_chain_verification_once()
    assert writer.report()["chain_problems"] == {}


def test_retention_aggregate_cached_plus_local_writes(writer):
    writer.write_events(events([tick(1)]))
    session = writer._session_factory()
    fresh = events([tick(2)])
    assert writer._retention_exceeded(session, fresh) is False
    # Rows landing behind the cache minute do not re-aggregate the
    # table on the next flush; forcing the cache stale re-reads it.
    writer._max_total_bytes = 1
    assert writer._retention_exceeded(session, fresh) is True
    writer._retention_cache = (0.0, 0)
    writer._retention_local_added = 0
    assert writer._retention_exceeded(session, fresh) is True


def test_large_log_write_stays_correct(writer):
    for start in range(1, 5001, 1000):
        writer.write_events(events(
            [tick(i) for i in range(start, start + 1000)]))
    # Overlapping window over covered ids rejected alone; the next
    # live ticks in the same flush still land.
    assert writer.write_events(
        [window(5005, 10)] + events([tick(5001), tick(5002)])) == 2
    report = writer.report()
    assert report["written"] == 5002
    assert report["open_gaps"] == {}
    assert writer.verify_chain(SCOPE)["ok"]
