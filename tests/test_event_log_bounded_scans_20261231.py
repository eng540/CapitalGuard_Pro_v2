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
from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
    EvaluationCheckpoint, EvaluationIntervalDeposit, EvaluationResult)
from capitalguard.infrastructure.db.models.event_log import (
    MarketEventBatchHead, MarketEventLog, MarketEventLogAnchor)
from capitalguard.infrastructure.db.models.progress_checkpoint import (
    EvidenceManifest, MarketEventReceipt, PathProgressCheckpoint)

SCOPE = ("binance", "Futures", "BTCUSDT")
KEY = "binance:Futures:BTCUSDT"


@pytest.fixture()
def writer(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'eventlog.sqlite'}")
    # The writer records Received/Persisted progress in the batch
    # transaction (five progress points), so its tables exist here
    # exactly as in production; bounded scans are still what is judged.
    Base.metadata.create_all(
        engine, tables=[EvaluationCheckpoint.__table__,
                        EvaluationIntervalDeposit.__table__,
                        EvaluationResult.__table__,
                        MarketEventLog.__table__,
                        MarketEventBatchHead.__table__,
                        MarketEventLogAnchor.__table__,
                        PathProgressCheckpoint.__table__,
                        MarketEventReceipt.__table__,
                        EvidenceManifest.__table__])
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


def _rewrite_head_range(writer, batch_seq, id_min, id_max):
    """Move a head's id range and re-sign it, isolating the range
    classification from batch/anchor tamper problems."""
    from capitalguard.domain.market_event import batch_fingerprint
    session = writer._session_factory()
    head = session.query(MarketEventBatchHead).filter_by(
        batch_seq=batch_seq).one()
    rows = (session.query(MarketEventLog)
            .filter_by(batch_seq=batch_seq)
            .order_by(MarketEventLog.position).all())
    head.id_min = id_min
    head.id_max = id_max
    head.fingerprint = batch_fingerprint(
        scope=SCOPE, batch_seq=batch_seq, id_min=id_min,
        id_max=id_max,
        event_fingerprints=[r.fingerprint for r in rows],
        prev_fingerprint=head.prev_fingerprint)
    session.commit()
    session.close()


def test_background_chunk_names_partial_batch_range_overlap(writer):
    # Reviewer 19942: the background chunk tracked prev_id_max but
    # never checked it, so a partially overlapping batch range --
    # a chain problem in verify_chain -- passed silently.
    writer.write_events(events([tick(1), tick(2)]))
    writer.write_events(events([tick(3), tick(4)]))
    _rewrite_head_range(writer, 2, id_min=2, id_max=4)
    writer.run_chain_verification_once()
    problems = writer.report()["chain_problems"][KEY]
    assert "batch_range_overlaps_previous:2" in problems


def test_background_chunk_late_refill_named_not_a_problem(writer):
    # Wholly below the previous head keeps verify_chain's late
    # refill semantics: named in the report, not a chain problem.
    writer.write_events(events([tick(1), tick(2)]))
    writer.write_events(events([tick(3), tick(4)]))
    _rewrite_head_range(writer, 2, id_min=1, id_max=2)
    writer.run_chain_verification_once()
    report = writer.report()
    assert report["chain_verification"]["out_of_order_batches"] == {
        KEY: [2]}
    problems = report["chain_problems"].get(KEY, [])
    assert not any("overlaps" in p for p in problems)


def test_chunk_event_bound_strict_across_oversized_head(
        writer, monkeypatch):
    # Reviewer 19940/3: the per-head query fetched every row before
    # the bound was checked.  With a 5-event budget, a 12-event
    # head verifies across three chunks, progress advancing only
    # when the head completes, never hashing past the budget.
    from capitalguard.application.services import event_log_shadow
    monkeypatch.setattr(
        event_log_shadow, "_CHAIN_VERIFY_CHUNK_EVENTS", 5)
    writer.write_events(events([tick(i) for i in range(1, 13)]))
    assert writer._verify_chain_chunk(SCOPE) is False
    state = writer._chain_state[SCOPE]
    assert state["partial"]["offset"] == 5
    assert state["through_seq"] == 0
    assert writer._verify_chain_chunk(SCOPE) is False
    assert writer._chain_state[SCOPE]["partial"]["offset"] == 10
    assert writer._verify_chain_chunk(SCOPE) is True
    report = writer.report()
    assert report["chain_problems"] == {}
    assert report["chain_verification"]["through_batch_seq"][KEY] == 1
    # A lying event_count cannot force an unbounded fetch either:
    # the limited query still proves the count mismatch.
    session = writer._session_factory()
    head = session.query(MarketEventBatchHead).one()
    head.event_count = 999999
    session.commit()
    session.close()
    writer.run_chain_verification_once()
    assert "count_mismatch:1" in writer.report()["chain_problems"][KEY]


def test_duty_sleep_holds_ratio_for_long_chunks(writer, monkeypatch):
    # Reviewer 19944: sleep capped at 30s broke the declared duty
    # for long chunks.  Duty is ~5% of one core since 2027-01-01
    # (20% was two-thirds of the compact CPU quota): a 10s chunk
    # sleeps 190s, uncapped.
    from capitalguard.application.services import event_log_shadow
    sleep = EventLogShadowWriter._chain_verify_duty_sleep
    assert sleep(10.0) == 190.0
    assert 10.0 / (10.0 + sleep(10.0)) <= 0.05
    assert sleep(7.5) == 142.5
    assert sleep(0.01) == 1.0  # floor only lowers the duty
    # And the worker actually wires that sleep in.
    sleeps = []
    clock = iter([0.0, 10.0, 10.0, 10.0])
    monkeypatch.setattr(event_log_shadow.time, "monotonic",
                        lambda: next(clock, 10.0))
    monkeypatch.setattr(event_log_shadow.time, "sleep",
                        sleeps.append)
    outcomes = iter([False, True])
    monkeypatch.setattr(writer, "_verify_chain_chunk",
                        lambda scope: next(outcomes))
    writer._chain_verification_worker([SCOPE])
    assert sleeps == [190.0]


def test_report_snapshot_coherent_during_concurrent_verification(
        writer):
    # Reviewer 19940/4 + 19945: state creation/updates and report()
    # reads are synchronized; a report mid-cycle never raises on a
    # mutating dict and never mixes progress with another head's
    # problems (problem keys are always a subset of progress keys,
    # a completion age only appears with progress behind it).
    for start in range(1, 301, 10):
        writer.write_events(events(
            [tick(i) for i in range(start, start + 10)]))
    worker = threading.Thread(
        target=writer.run_chain_verification_once, daemon=True)
    worker.start()
    reports = 0
    while worker.is_alive() or reports < 50:
        report = writer.report()
        verification = report["chain_verification"]
        through = verification["through_batch_seq"]
        assert set(report["chain_problems"]) <= set(through)
        for key, age in verification[
                "cycle_complete_age_seconds"].items():
            assert age is None or through[key] >= 1
        assert isinstance(verification["pending"], bool)
        reports += 1
    worker.join(timeout=30)
    assert not worker.is_alive()
    final = writer.report()
    assert final["chain_problems"] == {}
    assert final["chain_verification"][
        "cycle_complete_age_seconds"][KEY] is not None


def _delete_head(writer, batch_seq):
    session = writer._session_factory()
    session.query(MarketEventBatchHead).filter_by(
        batch_seq=batch_seq).delete()
    session.commit()
    session.close()


def test_partial_head_deleted_no_later_heads_cycle_ends_named(
        writer, monkeypatch):
    # Reviewer 19963/19964: the last head is deleted after a first
    # chunk saved its partial and no later head exists.  The stale
    # partial must not spin the worker forever with pending and an
    # unverified chain: the cycle ends and the deletion is named
    # (missing + the tail anchor that covered it), not hidden.
    from capitalguard.application.services import event_log_shadow
    monkeypatch.setattr(
        event_log_shadow, "_CHAIN_VERIFY_CHUNK_EVENTS", 5)
    writer.write_events(events([tick(i) for i in range(1, 13)]))
    assert writer._verify_chain_chunk(SCOPE) is False
    assert writer._chain_state[SCOPE]["partial"]["offset"] == 5
    _delete_head(writer, 1)
    # Bounded calls: a regression returns False forever here
    # instead of hanging run_chain_verification_once.
    assert writer._verify_chain_chunk(SCOPE) is True
    state = writer._chain_state[SCOPE]
    assert state["partial"] is None
    assert state["cycle_complete_mono"] is not None
    problems = writer.report()["chain_problems"][KEY]
    assert "missing_batch_seq:1" in problems
    assert "tail_batch_deleted:1" in problems
    # The next full cycle also terminates and keeps naming the
    # deleted batch instead of completing silently clean.
    writer.run_chain_verification_once()
    problems = writer.report()["chain_problems"][KEY]
    assert "missing_batch_seq:1" in problems
    assert "tail_batch_deleted:1" in problems


def test_partial_head_deleted_with_later_head_names_missing(
        writer, monkeypatch):
    # Same deletion with a later head present: the gap is named
    # missing_batch_seq and the cycle terminates.
    from capitalguard.application.services import event_log_shadow
    monkeypatch.setattr(
        event_log_shadow, "_CHAIN_VERIFY_CHUNK_EVENTS", 5)
    writer.write_events(events([tick(1), tick(2)]))
    writer.write_events(events([tick(i) for i in range(3, 15)]))
    writer.write_events(events([tick(15), tick(16)]))
    assert writer._verify_chain_chunk(SCOPE) is False
    assert writer._chain_state[SCOPE]["partial"]["seq"] == 2
    _delete_head(writer, 2)
    assert writer._verify_chain_chunk(SCOPE) is True
    assert writer._chain_state[SCOPE]["partial"] is None
    problems = writer.report()["chain_problems"][KEY]
    assert "missing_batch_seq:2" in problems


def test_partial_head_replaced_restarts_with_full_checks(
        writer, monkeypatch):
    # A head replaced mid-verification (same seq, re-signed with a
    # broken prev link) must not resume from the old head's saved
    # prefix, which skipped the prev-link check: it restarts from
    # position 0 and the broken link is named.
    from capitalguard.application.services import event_log_shadow
    from capitalguard.domain.market_event import batch_fingerprint
    monkeypatch.setattr(
        event_log_shadow, "_CHAIN_VERIFY_CHUNK_EVENTS", 5)
    writer.write_events(events([tick(i) for i in range(1, 13)]))
    assert writer._verify_chain_chunk(SCOPE) is False
    assert writer._chain_state[SCOPE]["partial"]["offset"] == 5
    session = writer._session_factory()
    head = session.query(MarketEventBatchHead).one()
    rows = (session.query(MarketEventLog)
            .filter_by(batch_seq=1)
            .order_by(MarketEventLog.position).all())
    head.prev_fingerprint = "replaced-prev"
    head.fingerprint = batch_fingerprint(
        scope=SCOPE, batch_seq=1, id_min=head.id_min,
        id_max=head.id_max,
        event_fingerprints=[r.fingerprint for r in rows],
        prev_fingerprint="replaced-prev")
    session.commit()
    session.close()
    # Restarted head re-verifies across chunks and terminates.
    outcomes = [writer._verify_chain_chunk(SCOPE)
                for _ in range(3)]
    assert outcomes[-1] is True
    assert writer._chain_state[SCOPE]["partial"] is None
    problems = writer.report()["chain_problems"][KEY]
    assert "prev_link_broken:1" in problems
