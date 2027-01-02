"""Futures ``gap`` + BNB ``StaleLeaseError`` boot blockers (2027-01-02).

Live state after 36554657: Spot ``awaiting_batch`` closed, but boot
resume still fatal-blocked in 11 Futures scopes -- ten with the bare
plan blocker ``gap`` and BNB with
``reconcile_blocked:StaleLeaseError`` -- so observers/outbox never
started and /ready stayed 503.

Two code causes, proven here:

1. ``gap`` is ``verified_recovery_plan``'s named stop when the next
   verified batch after the recorded one starts past
   ``last_evaluated + 1``: an unevaluated hole between verified
   batches.  It is only reachable after chain + tail anchor verified
   clean in ``resume_scope`` (a deleted/tampered intermediate batch
   stops earlier with its own fatal code), so it is the same
   source-data-absent class as ``hole:received/persisted`` (reviewer
   20846 degraded), yet it was classified fatal for the whole
   process.  No interval is handed over the hole and the marker
   never moves; selective recovery is the designed healer.
2. Boot acquires the path lease at the live-worker TTL (15s) but
   never renews it while ``resume_scope`` verifies a scope; a scope
   whose verification over the remote database outlasts the TTL
   fences itself stale at the first healing write
   (``StaleLeaseError``) even though nobody else took the lease.
   The wiring must renew the lease it holds, exactly like the live
   worker, and stop renewing the moment the CAS is lost.
"""
import json
import time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.boot_resume_wiring import (
    resume_scopes_with_lease, run_boot_progress_resume)
from capitalguard.application.services.evaluation_checkpoint import (
    CheckpointKey)
from capitalguard.application.services.event_log_shadow import (
    upsert_tail_anchor)
from capitalguard.application.services.progress_checkpoints import (
    ProgressCheckpointStore, ProgressPoint, ReceiptInput,
    _point_fingerprint)
from capitalguard.application.services.progress_resumer import (
    ResumeReport, degraded_boot_scopes, fatal_boot_blockers)
from capitalguard.application.services.worker_lease import (
    StaleLeaseError, WorkerLeaseStore)
from capitalguard.domain.market_event import (
    MarketEvent, batch_fingerprint)
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
    EvaluationCheckpoint, EvaluationIntervalDeposit, EvaluationResult)
from capitalguard.infrastructure.db.models.event_log import (
    MarketEventBatchHead, MarketEventLog, MarketEventLogAnchor)
from capitalguard.infrastructure.db.models.path_lease import PathLease
from capitalguard.infrastructure.db.models.progress_checkpoint import (
    EvidenceManifest, MarketEventReceipt, PathProgressCheckpoint)

KEY_GAP = CheckpointKey("binance", "Futures", "ADAUSDT")
KEY_OK = CheckpointKey("binance", "Futures", "BTCUSDT")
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
        f"sqlite:///{tmp_path}/futures_gap.db",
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


def _seed_gap_scope(factory):
    """Marker evaluated through batch 1 (1-10); batch 2 (21-30) is
    verified and persisted, ids 11-20 absent from every durable
    table -- the live Futures shape."""
    session = factory()
    progress = ProgressCheckpointStore()
    first = _batch(session, KEY_GAP, 1, 10, 1)
    second = _batch(session, KEY_GAP, 21, 30, 2)
    progress.record_received(session, KEY_GAP, [
        ReceiptInput(1, 10, first.fingerprint(), "live", 1000),
        ReceiptInput(21, 30, second.fingerprint(), "live", 1000)])
    progress.record_persisted_intervals(
        session, KEY_GAP, [(1, 10), (21, 30)], batch_seq=2)
    _progress_row(session, KEY_GAP, ProgressPoint.EVALUATED, 1,
                  [(1, 10)])
    session.add(EvaluationCheckpoint(
        venue=KEY_GAP.venue, market=KEY_GAP.market,
        symbol=KEY_GAP.symbol, generation=1,
        interval_start_agg_id=1, last_evaluated_agg_id=10,
        batch_seq=1, interval_fingerprint="a" * 64))
    session.commit()
    session.close()


def _seed_healthy_scope(factory):
    session = factory()
    progress = ProgressCheckpointStore()
    event = _batch(session, KEY_OK, 1, 10, 1)
    progress.record_received(session, KEY_OK, [
        ReceiptInput(1, 10, event.fingerprint(), "live", 1000)])
    progress.record_persisted_intervals(
        session, KEY_OK, [(1, 10)], batch_seq=1)
    session.commit()
    session.close()


def test_futures_gap_is_degraded_not_fatal(factory):
    _seed_gap_scope(factory)
    _seed_healthy_scope(factory)

    reports = run_boot_progress_resume(factory)

    gap = reports[KEY_GAP.scope]
    assert "gap" in gap.blockers, gap.blockers
    # The hole stays named per scope; nothing is consumed over it.
    assert any(b.startswith("hole:received:11-20")
               for b in gap.blockers), gap.blockers
    assert fatal_boot_blockers(reports) == {}
    degraded = degraded_boot_scopes(reports)
    assert "gap" in degraded[KEY_GAP.scope]
    assert KEY_OK.scope not in degraded
    session = factory()
    marker = session.query(EvaluationCheckpoint).filter_by(
        venue=KEY_GAP.venue, market=KEY_GAP.market,
        symbol=KEY_GAP.symbol).one()
    assert marker.last_evaluated_agg_id == 10
    assert marker.batch_seq == 1
    session.close()

    # Second boot: same named degraded state, no worsening.
    reports2 = run_boot_progress_resume(factory)
    assert fatal_boot_blockers(reports2) == {}
    assert "gap" in degraded_boot_scopes(reports2)[KEY_GAP.scope]


def test_gap_classification_is_exact_and_tamper_stays_fatal(factory):
    def report(blockers):
        return ResumeReport(KEY_OK, 1, (), (), (), (), blockers, None)
    # Only the plan's exact bare code is degraded; the candidate
    # form and integrity codes stay fatal.
    for blockers in (("gap:11-20",),
                     ("late_refill_batch:3",),
                     ("reconcile_blocked:StaleLeaseError",),
                     ("prev_link_broken:2",)):
        reports = {KEY_OK.scope: report(blockers)}
        assert fatal_boot_blockers(reports), blockers
        assert degraded_boot_scopes(reports) == {}
    reports = {KEY_OK.scope: report(("gap",))}
    assert fatal_boot_blockers(reports) == {}
    assert degraded_boot_scopes(reports) == {KEY_OK.scope: ("gap",)}

    # A tampered post-hole batch never reaches the plan: chain
    # verification stops it fatal with its own code, not ``gap``.
    _seed_gap_scope(factory)
    session = factory()
    row = session.query(MarketEventLog).filter_by(
        venue=KEY_GAP.venue, market=KEY_GAP.market,
        symbol=KEY_GAP.symbol, batch_seq=2).one()
    row.price = "999"
    session.commit()
    session.close()
    reports = run_boot_progress_resume(factory)
    assert fatal_boot_blockers(reports), reports[KEY_GAP.scope].blockers
    assert "gap" not in reports[KEY_GAP.scope].blockers


class _SlowResumer:
    """Resume that outlasts the lease TTL, then fences its healing
    write exactly like ``BootProgressResumer._verify_fencing``."""

    def __init__(self, factory, sleep_seconds, takeover=False):
        self._factory = factory
        self._sleep = sleep_seconds
        self._takeover = takeover
        self._lease_owner_id = None

    def resume_scope(self, key, *, generation=None,
                     frontier_agg_id=None):
        if self._takeover:
            # A foreign owner takes the scope mid-resume: expire our
            # lease and CAS-acquire it as someone else.
            session = self._factory()
            lease = session.query(PathLease).filter_by(
                venue=key.venue, market=key.market,
                symbol=key.symbol).one()
            from datetime import datetime, timedelta, timezone
            lease.expires_at = datetime.now(timezone.utc) \
                - timedelta(seconds=60)
            session.commit()
            WorkerLeaseStore().acquire(
                session, key, "foreign-worker", ttl_seconds=60)
            session.commit()
            session.close()
        time.sleep(self._sleep)
        session = self._factory()
        try:
            WorkerLeaseStore().verify_fencing(
                session, key, self._lease_owner_id, generation)
            blockers = ()
        except StaleLeaseError:
            session.rollback()
            blockers = ("reconcile_blocked:StaleLeaseError",)
        finally:
            session.close()
        return ResumeReport(key, generation, (), (), (), (),
                            blockers, None)


def test_boot_lease_renewed_during_slow_resume(factory):
    _seed_healthy_scope(factory)
    # Sleep outlasts the 2s TTL (SQLite expiry is second-precision,
    # so a 1s TTL could lapse before the first renewal tick).
    resumer = _SlowResumer(factory, sleep_seconds=2.6)
    reports = resume_scopes_with_lease(
        factory, resumer, [KEY_OK],
        lease_ttl_seconds=2, lease_renew_interval_seconds=0.2)
    assert reports[KEY_OK.scope].blockers == (), \
        reports[KEY_OK.scope].blockers
    assert fatal_boot_blockers(reports) == {}


def test_foreign_takeover_still_fences_stale(factory):
    _seed_healthy_scope(factory)
    resumer = _SlowResumer(factory, sleep_seconds=0.5, takeover=True)
    reports = resume_scopes_with_lease(
        factory, resumer, [KEY_OK],
        lease_ttl_seconds=5, lease_renew_interval_seconds=0.1)
    # Renewal must never resurrect or extend a lost lease: the
    # fencing check still rejects whole, named fatal.
    assert reports[KEY_OK.scope].blockers == (
        "reconcile_blocked:StaleLeaseError",)
    assert fatal_boot_blockers(reports)
    session = factory()
    lease = session.query(PathLease).filter_by(
        venue=KEY_OK.venue, market=KEY_OK.market,
        symbol=KEY_OK.symbol).one()
    assert lease.owner_id == "foreign-worker"
    session.close()
