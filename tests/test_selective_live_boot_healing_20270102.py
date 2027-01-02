"""Boot healing of the 29 blocked scopes (2027-01-02).

Live state: migration stamped, boot resume verification failed in
29 scopes -- ``received_gap`` holes and ``reconcile_blocked``
ordering ``persisted>received`` -- so observers never started and
selective recovery (whose scheduler lives inside AlertService.start)
could never run, flag or no flag.  Two code causes, both proven
here against a state simulating those scopes:

1. ``ProgressCheckpointStore._apply`` rejected ANY advance while a
   pre-existing ordering violation stood, including the partial
   healing advances of ``reconcile_legacy_receipts`` (chunked at
   1000 receipts): a lagging Received point could never catch up
   to Persisted, so every boot rolled the healing back whole.
2. A scope-local received/persisted hole (source data absent) was
   classified fatal for the whole process: one unhealable scope
   held every healthy scope and startup itself hostage, instead
   of the declared owner-only degraded state the reviewer ordered
   (20846: heal what the log proves through the fenced writer,
   name what remains degraded per scope, block nobody else, never
   widen/disable a verification threshold to force boot).
"""
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.boot_resume_wiring import (
    run_boot_progress_resume)
from capitalguard.application.services.evaluation_checkpoint import (
    CheckpointKey)
from capitalguard.application.services.event_log_shadow import (
    upsert_tail_anchor)
from capitalguard.application.services.progress_checkpoints import (
    ProgressCheckpointStore, ProgressOrderingError, ProgressPoint,
    ReceiptInput, _point_fingerprint)
from capitalguard.application.services.progress_resumer import (
    ResumeReport, boot_resume_summary, degraded_boot_scopes,
    fatal_boot_blockers)
from capitalguard.domain.market_event import (
    MarketEvent, batch_fingerprint)
from capitalguard.infrastructure.db.migration_retry import (
    is_retryable_lock_error)
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
    EvaluationCheckpoint, EvaluationIntervalDeposit, EvaluationResult)
from capitalguard.infrastructure.db.models.event_log import (
    MarketEventBatchHead, MarketEventLog, MarketEventLogAnchor)
from capitalguard.infrastructure.db.models.path_lease import PathLease
from capitalguard.infrastructure.db.models.progress_checkpoint import (
    EvidenceManifest, MarketEventReceipt, PathProgressCheckpoint)

KEY_A = CheckpointKey("binance", "Futures", "APTUSDT")   # ordering
KEY_B = CheckpointKey("binance", "Futures", "ADAUSDT")   # received_gap
KEY_C = CheckpointKey("binance", "Futures", "BTCUSDT")   # healthy
TABLES = [EvaluationCheckpoint.__table__,
          EvaluationIntervalDeposit.__table__,
          EvaluationResult.__table__, MarketEventLog.__table__,
          MarketEventBatchHead.__table__,
          MarketEventLogAnchor.__table__,
          PathProgressCheckpoint.__table__,
          MarketEventReceipt.__table__, EvidenceManifest.__table__,
          PathLease.__table__]


@pytest.fixture()
def factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/healing.db",
        connect_args={"timeout": 30})
    Base.metadata.create_all(engine, tables=TABLES)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


def _event(key, agg_id, window=1):
    return MarketEvent(
        venue=key.venue, market=key.market, symbol=key.symbol,
        agg_id=agg_id, price="100", qty="1", event_time_ms=1000,
        receive_time_ms=1000, source="live",
        sequence_state="window" if window > 1 else "single",
        window_n=window, low="99", high="101",
        event_time_end_ms=1000, legs_json=None)


def _batch(session, key, start, end, batch_seq):
    """One window event covering [start, end], head + anchor."""
    event = _event(key, end, window=end - start + 1)
    session.add(MarketEventLog(
        venue=key.venue, market=key.market, symbol=key.symbol,
        agg_id=end, price="100", qty="1", event_time_ms=1000,
        receive_time_ms=1000, sources="live",
        sequence_state="window", window_n=end - start + 1,
        low="99", high="101", event_time_end_ms=1000, legs_json=None,
        fingerprint=event.fingerprint(), batch_seq=batch_seq,
        position=0))
    previous = (session.query(MarketEventBatchHead)
                .filter_by(venue=key.venue, market=key.market,
                           symbol=key.symbol)
                .filter(MarketEventBatchHead.batch_seq < batch_seq)
                .order_by(MarketEventBatchHead.batch_seq.desc())
                .first())
    prev_fp = previous.fingerprint if previous is not None else ""
    head_fp = batch_fingerprint(
        scope=key.scope, batch_seq=batch_seq, id_min=start,
        id_max=end, event_fingerprints=[event.fingerprint()],
        prev_fingerprint=prev_fp)
    session.add(MarketEventBatchHead(
        venue=key.venue, market=key.market, symbol=key.symbol,
        batch_seq=batch_seq, id_min=start, id_max=end, event_count=1,
        fingerprint=head_fp, prev_fingerprint=prev_fp))
    session.flush()
    upsert_tail_anchor(session, key.scope, batch_seq=batch_seq,
                       head_fingerprint=head_fp, id_max=end,
                       event_count=1)
    session.flush()
    return event


def _progress_row(session, key, point, origin, coverage):
    bound = coverage[0][1] if coverage and coverage[0][0] <= origin \
        else origin - 1
    session.add(PathProgressCheckpoint(
        venue=key.venue, market=key.market, symbol=key.symbol,
        point=point.value, origin_agg_id=origin,
        contiguous_bound=bound,
        max_seen_agg_id=max(e for _s, e in coverage),
        coverage_json=json.dumps([list(i) for i in coverage]),
        holes_json="[]",
        fingerprint=_point_fingerprint(
            key, point, origin, bound, coverage)))
    session.flush()


def test_partial_healing_advance_not_rejected_by_preexisting_violation(
        factory):
    """The deadlock: Received lagging Persisted could never catch
    up in partial steps.  Healing advances that create/worsen no
    violation pass; advances that would break ordering still fail
    whole, before mutation (thresholds unchanged)."""
    session = factory()
    progress = ProgressCheckpointStore()
    progress.record_received(session, KEY_A, [ReceiptInput(
        1, 10, "a" * 64, "live", 1000)])
    _progress_row(session, KEY_A, ProgressPoint.PERSISTED, 1,
                  [(1, 20)])
    session.commit()
    snap = progress.snapshot(session, KEY_A)
    assert snap.violations == ("ordering:persisted>received:20>10",)
    # Partial catch-up (still below Persisted): allowed, it heals.
    state = progress.record_received(session, KEY_A, [ReceiptInput(
        11, 15, "b" * 64, "legacy_log_reconcile", 1000)])
    assert state.contiguous_bound == 15
    # Completing the catch-up clears the violation.
    progress.record_received(session, KEY_A, [ReceiptInput(
        16, 20, "c" * 64, "legacy_log_reconcile", 1000)])
    session.commit()
    assert progress.snapshot(session, KEY_A).violations == ()
    # A NEW violation is still rejected whole: Persisted past
    # Received, and Evaluated past Persisted, never land.
    with pytest.raises(ProgressOrderingError):
        progress.record_persisted_intervals(session, KEY_A, [(21, 30)])
    session.rollback()
    snap = progress.snapshot(session, KEY_A)
    assert snap.bound(ProgressPoint.PERSISTED) == 20
    assert snap.bound(ProgressPoint.RECEIVED) == 20
    session.close()


def _seed_ordering_scope(factory):
    """Persisted bound 2000, Received bound 10, log rows 1..2010
    with receipts only for the first window: reconcile must
    reconstruct 2000 receipts in two chunks, the first of which
    still lags Persisted (the live deadlock shape)."""
    session = factory()
    progress = ProgressCheckpointStore()
    events = [_event(KEY_A, agg) for agg in range(1, 2011)]
    session.bulk_save_objects([
        MarketEventLog(
            venue=KEY_A.venue, market=KEY_A.market,
            symbol=KEY_A.symbol, agg_id=e.agg_id, price="100",
            qty="1", event_time_ms=1000, receive_time_ms=1000,
            sources="live", sequence_state="single", window_n=1,
            low="99", high="101", event_time_end_ms=1000,
            legs_json=None, fingerprint=e.fingerprint(),
            batch_seq=1, position=e.agg_id - 1) for e in events])
    head_fp = batch_fingerprint(
        scope=KEY_A.scope, batch_seq=1, id_min=1, id_max=2010,
        event_fingerprints=[e.fingerprint() for e in events],
        prev_fingerprint="")
    session.add(MarketEventBatchHead(
        venue=KEY_A.venue, market=KEY_A.market, symbol=KEY_A.symbol,
        batch_seq=1, id_min=1, id_max=2010, event_count=len(events),
        fingerprint=head_fp, prev_fingerprint=""))
    session.flush()
    upsert_tail_anchor(session, KEY_A.scope, batch_seq=1,
                       head_fingerprint=head_fp, id_max=2010,
                       event_count=len(events))
    progress.record_received(session, KEY_A, [
        ReceiptInput(e.agg_id, e.agg_id, e.fingerprint(), "live",
                     1000) for e in events[:10]])
    _progress_row(session, KEY_A, ProgressPoint.PERSISTED, 1,
                  [(1, 2000)])
    session.commit()
    session.close()


def _seed_gap_scope(factory):
    """Received/Persisted hole 11-20 with no log rows there: the
    source data is absent from every durable table, so boot cannot
    re-anchor it; it must remain named degraded, scope-local."""
    session = factory()
    progress = ProgressCheckpointStore()
    first = _batch(session, KEY_B, 1, 10, 1)
    second = _batch(session, KEY_B, 21, 30, 2)
    progress.record_received(session, KEY_B, [
        ReceiptInput(1, 10, first.fingerprint(), "live", 1000),
        ReceiptInput(21, 30, second.fingerprint(), "live", 1000)])
    progress.record_persisted_intervals(
        session, KEY_B, [(1, 10), (21, 30)], batch_seq=2)
    session.commit()
    session.close()


def _seed_healthy_scope(factory):
    session = factory()
    progress = ProgressCheckpointStore()
    event = _batch(session, KEY_C, 1, 10, 1)
    progress.record_received(session, KEY_C, [
        ReceiptInput(1, 10, event.fingerprint(), "live", 1000)])
    progress.record_persisted_intervals(
        session, KEY_C, [(1, 10)], batch_seq=1)
    session.commit()
    session.close()


def test_boot_heals_ordering_and_degrades_gap_without_blocking(
        factory):
    _seed_ordering_scope(factory)
    _seed_gap_scope(factory)
    _seed_healthy_scope(factory)

    reports = run_boot_progress_resume(factory)

    # Nothing here is fatal to the process any more: the ordering
    # scope healed from the log, the gap scope is degraded named,
    # the healthy scope resumed; tamper-class blockers stay fatal
    # (next test).
    assert fatal_boot_blockers(reports) == {}
    degraded = degraded_boot_scopes(reports)
    assert set(degraded) == {KEY_B.scope}
    assert any(b.startswith("hole:received:11-20")
               for b in degraded[KEY_B.scope])

    healed = reports[KEY_A.scope]
    assert healed.snapshot.violations == ()
    assert healed.snapshot.bound(ProgressPoint.RECEIVED) == 2010
    assert healed.snapshot.bound(ProgressPoint.PERSISTED) == 2010
    assert any(h.startswith("receipts_reconstructed:2000")
               for h in healed.healing), healed.healing
    assert any(h.startswith("ordering_healed:")
               for h in healed.healing), healed.healing
    assert not any(b.startswith(("ordering:", "reconcile_blocked:"))
                   for b in healed.blockers), healed.blockers

    gap = reports[KEY_B.scope]
    assert any(h.startswith("degraded:received_gap:11-20")
               for h in gap.healing), gap.healing
    # Bounds never consumed past the hole on trust.
    assert gap.snapshot.bound(ProgressPoint.RECEIVED) == 10
    assert gap.snapshot.bound(ProgressPoint.PERSISTED) == 10

    # Healing writes went through the fenced writer: the progress
    # rows carry exactly the lease generation boot acquired.
    session = factory()
    rows = {row.point: row for row in session.query(
        PathProgressCheckpoint).filter_by(
            venue=KEY_A.venue, market=KEY_A.market,
            symbol=KEY_A.symbol)}
    assert healed.generation is not None
    assert rows["received"].generation == healed.generation
    assert rows["persisted"].generation == healed.generation
    session.close()

    # Owner summary carries the per-scope healing report and the
    # degraded declaration (owner-only surface).
    summary = boot_resume_summary(reports)
    assert summary[":".join(KEY_A.scope)]["healing"]
    assert summary[":".join(KEY_B.scope)]["degraded"] is True
    assert summary[":".join(KEY_C.scope)]["degraded"] is False

    # A second boot is idempotent: healed stays healed, degraded
    # stays named, nothing repeats or worsens.
    reports2 = run_boot_progress_resume(factory)
    assert fatal_boot_blockers(reports2) == {}
    assert set(degraded_boot_scopes(reports2)) == {KEY_B.scope}
    assert reports2[KEY_A.scope].snapshot.violations == ()


def test_tamper_and_evaluated_ordering_stay_fatal():
    """Degraded classification is narrow: integrity failures and
    evaluated/financial ordering still fail boot closed."""
    def report(blockers):
        return ResumeReport(KEY_C, 1, (), (), (), (), blockers, None)
    for blockers in (
            ("event_tampered:3:9",),
            ("ordering:evaluated>persisted:30>20",),
            ("reconcile_blocked:ordering:evaluated>persisted:30>20",),
            ("resume_failed:OperationalError:08006",),
            ("lease_held_by_live_owner:owner_sha256=abc",)):
        reports = {KEY_C.scope: report(blockers)}
        assert fatal_boot_blockers(reports), blockers
        assert degraded_boot_scopes(reports) == {}
    for blockers in (
            ("hole:received:11-20:received_gap",),
            ("ordering:persisted>received:20>10",),
            ("reconcile_blocked:ordering:persisted>received:20>10",)):
        reports = {KEY_C.scope: report(blockers)}
        assert fatal_boot_blockers(reports) == {}
        assert set(degraded_boot_scopes(reports)) == {KEY_C.scope}


def _seed_persisted_past_received(factory, *, evaluated=10,
                                  financial=None):
    """Reviewer 20854 counterexample shape: R=10, P=20, E as given,
    with a trusted marker at 20 and deposits covering 1-20, so
    marker+deposits alone would let Evaluated climb to 20."""
    session = factory()
    progress = ProgressCheckpointStore()
    progress.record_received(session, KEY_A, [ReceiptInput(
        1, 10, "a" * 64, "live", 1000)])
    _progress_row(session, KEY_A, ProgressPoint.PERSISTED, 1,
                  [(1, 20)])
    _progress_row(session, KEY_A, ProgressPoint.EVALUATED, 1,
                  [(1, evaluated)])
    if financial is not None:
        _progress_row(session, KEY_A,
                      ProgressPoint.FINANCIALLY_COMMITTED, 1,
                      [(1, financial)])
    session.add(EvaluationCheckpoint(
        venue=KEY_A.venue, market=KEY_A.market, symbol=KEY_A.symbol,
        interval_start_agg_id=11, last_evaluated_agg_id=20,
        batch_seq=2, interval_fingerprint="e" * 64, generation=1))
    for start, end, batch_seq in ((1, 10, 1), (11, 20, 2)):
        session.add(EvaluationIntervalDeposit(
            venue=KEY_A.venue, market=KEY_A.market,
            symbol=KEY_A.symbol, interval_start_agg_id=start,
            interval_end_agg_id=end, batch_seq=batch_seq,
            interval_fingerprint="d" * 64, generation=1,
            result_count=1, result_fingerprint="f" * 64))
    session.commit()
    session.close()


def test_evaluated_never_crosses_received_under_persisted_gap(
        factory):
    """20854: both Evaluated-raising paths refuse to certify past
    Received while persisted>received stands; once Received is
    healed to Persisted the same backfill lands (guard, not a
    blanket block)."""
    _seed_persisted_past_received(factory)
    session = factory()
    progress = ProgressCheckpointStore()
    snap = progress.snapshot(session, KEY_A)
    assert snap.bound(ProgressPoint.RECEIVED) == 10
    assert snap.bound(ProgressPoint.PERSISTED) == 20
    assert snap.bound(ProgressPoint.EVALUATED) == 10
    # Boot backfill path: deposits+marker for 11-20 must not raise
    # E to 20 over the broken Received horizon.
    with pytest.raises(ProgressOrderingError,
                       match=r"ordering:evaluated>received:20>10"):
        progress.backfill_evaluated_from_deposits(session, KEY_A)
    session.rollback()
    assert progress.snapshot(session, KEY_A).bound(
        ProgressPoint.EVALUATED) == 10
    # Live mark path: same refusal, before any mutation.
    with pytest.raises(ProgressOrderingError,
                       match=r"ordering:evaluated>received:20>10"):
        progress.mark_evaluated(session, KEY_A, start=11, end=20,
                                generation=1)
    session.rollback()
    assert progress.snapshot(session, KEY_A).bound(
        ProgressPoint.EVALUATED) == 10
    # Healing Received first (the boot re-anchor order) unblocks
    # the identical backfill: E reaches 20 only over proven intake.
    progress.record_received(session, KEY_A, [ReceiptInput(
        11, 20, "b" * 64, "legacy_log_reconcile", 1000)])
    state = progress.backfill_evaluated_from_deposits(
        session, KEY_A)
    session.commit()
    assert state.contiguous_bound == 20
    snap = progress.snapshot(session, KEY_A)
    assert snap.bound(ProgressPoint.EVALUATED) == 20
    assert snap.violations == ()
    session.close()


def test_financial_never_crosses_received_under_persisted_gap(
        factory):
    """20854, financial leg: even with Evaluated already standing
    past Received (pre-existing), Financially committed must not
    advance past Received on deposit+outbox proof alone."""
    _seed_persisted_past_received(factory, evaluated=20,
                                 financial=10)
    session = factory()
    progress = ProgressCheckpointStore()
    with pytest.raises(
            ProgressOrderingError,
            match=r"ordering:financially_committed>received:20>10"):
        progress.mark_financially_committed(
            session, KEY_A, start=11, end=20, generation=1,
            outbox_intent_keys=("intent-11-20",))
    session.rollback()
    assert progress.snapshot(session, KEY_A).bound(
        ProgressPoint.FINANCIALLY_COMMITTED) == 10
    session.close()


def test_migration_deadlock_sqlstate_is_retryable():
    """Reviewer 20835 boundary: a 40P01 deadlock victim in the
    entrypoint migration retries bounded like the other lock-class
    failures instead of crash-looping the boot."""
    class Deadlock(Exception):
        sqlstate = "40P01"
    assert is_retryable_lock_error(Deadlock())
