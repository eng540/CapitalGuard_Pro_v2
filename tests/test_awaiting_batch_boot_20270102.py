"""awaiting_batch must not deadlock boot (live 2027-01-02).

After 0d5db45c the 11 kline-gap scopes healed, but boot resume
then failed closed on 11 Spot scopes whose only fatal blocker
was ``awaiting_batch``: observers/outbox never started, so the
first/next verified batch those scopes await could never be
written -- a circular wait.  ``awaiting_batch`` is the verified
recovery plan's named stop when chain + tail anchor verified
clean and no unevaluated batch exists after the recorded one
(no batch yet -- the marker was created by lease acquisition --
or fully caught up to the anchored tail).  No interval is
handed out and no bound is consumed, so it is a designed
non-fatal state, exactly matched; every integrity failure
keeps its own named blocker and stays fatal.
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
    ProgressCheckpointStore, ProgressPoint, ReceiptInput,
    _point_fingerprint)
from capitalguard.application.services.progress_resumer import (
    ResumeReport, boot_resume_summary, degraded_boot_scopes,
    fatal_boot_blockers)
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

EMPTY_SPOT = CheckpointKey("binance", "Spot", "ADAUSDT")
CAUGHT_UP_SPOT = CheckpointKey("binance", "Spot", "BTCUSDT")
BACKLOG_FUTURES = CheckpointKey("binance", "Futures", "ETHUSDT")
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
        f"sqlite:///{tmp_path}/awaiting.db",
        connect_args={"timeout": 30})
    Base.metadata.create_all(engine, tables=TABLES)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


def _batch(session, key, start, end, batch_seq):
    event = MarketEvent(
        venue=key.venue, market=key.market, symbol=key.symbol,
        agg_id=end, price="100", qty="1", event_time_ms=1000,
        receive_time_ms=1000, source="live",
        sequence_state="window", window_n=end - start + 1,
        low="99", high="101", event_time_end_ms=1000, legs_json=None)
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


def _seed(factory):
    session = factory()
    progress = ProgressCheckpointStore()
    # Lease-created marker only: no batch, no progress rows.  This
    # is how a watched Spot scope exists before its first tick
    # batch lands (worker-lease acquisition creates the marker).
    session.add(EvaluationCheckpoint(
        venue=EMPTY_SPOT.venue, market=EMPTY_SPOT.market,
        symbol=EMPTY_SPOT.symbol, generation=1))
    # Fully caught up to the anchored tail.
    event = _batch(session, CAUGHT_UP_SPOT, 1, 10, 1)
    progress.record_received(session, CAUGHT_UP_SPOT, [
        ReceiptInput(1, 10, event.fingerprint(), "live", 1000)])
    progress.record_persisted_intervals(
        session, CAUGHT_UP_SPOT, [(1, 10)], batch_seq=1)
    session.add(PathProgressCheckpoint(
        venue=CAUGHT_UP_SPOT.venue, market=CAUGHT_UP_SPOT.market,
        symbol=CAUGHT_UP_SPOT.symbol,
        point=ProgressPoint.EVALUATED.value, origin_agg_id=1,
        contiguous_bound=10, max_seen_agg_id=10,
        coverage_json=json.dumps([[1, 10]]), holes_json="[]",
        fingerprint=_point_fingerprint(
            CAUGHT_UP_SPOT, ProgressPoint.EVALUATED, 1, 10,
            [(1, 10)])))
    session.add(EvaluationCheckpoint(
        venue=CAUGHT_UP_SPOT.venue, market=CAUGHT_UP_SPOT.market,
        symbol=CAUGHT_UP_SPOT.symbol, interval_start_agg_id=1,
        last_evaluated_agg_id=10, batch_seq=1,
        interval_fingerprint="e" * 64, generation=1))
    # Healthy scope with a verified unevaluated backlog.
    _batch(session, BACKLOG_FUTURES, 1, 5, 1)
    session.commit()
    session.close()


def test_awaiting_batch_scopes_do_not_block_boot(factory):
    _seed(factory)
    reports = run_boot_progress_resume(factory)

    # Neither awaiting shape is fatal or degraded, and the healthy
    # backlog scope resumes beside them: boot completes, so the
    # observers that write the awaited batch may start.
    assert fatal_boot_blockers(reports) == {}
    assert degraded_boot_scopes(reports) == {}
    summary = boot_resume_summary(reports)
    for key in (EMPTY_SPOT, CAUGHT_UP_SPOT):
        assert "awaiting_batch" in reports[key.scope].blockers
        assert summary[":".join(key.scope)]["degraded"] is False
    assert any(b.startswith("boot_evaluator_unavailable:1-5")
               for b in reports[BACKLOG_FUTURES.scope].blockers)

    # No bound consumed before the first verified batch: the empty
    # scope stays unknown (None, never zero), evaluates nothing,
    # and gains no progress/deposit rows at boot.
    empty = reports[EMPTY_SPOT.scope]
    assert empty.evaluated_intervals == ()
    for point in ProgressPoint:
        assert empty.snapshot.bound(point) is None
    session = factory()
    try:
        assert session.query(PathProgressCheckpoint).filter_by(
            symbol=EMPTY_SPOT.symbol).count() == 0
        assert session.query(EvaluationIntervalDeposit).filter_by(
            symbol=EMPTY_SPOT.symbol).count() == 0
        marker = session.query(EvaluationCheckpoint).filter_by(
            symbol=EMPTY_SPOT.symbol).one()
        assert marker.last_evaluated_agg_id is None
        assert marker.batch_seq is None
    finally:
        session.close()

    # Caught-up bounds are exactly the proven tail, unmoved.
    caught = reports[CAUGHT_UP_SPOT.scope]
    assert caught.snapshot.bound(ProgressPoint.RECEIVED) == 10
    assert caught.snapshot.bound(ProgressPoint.PERSISTED) == 10
    assert caught.snapshot.bound(ProgressPoint.EVALUATED) == 10
    assert caught.evaluated_intervals == ()

    # Second boot is idempotent: still awaiting, still not fatal.
    reports2 = run_boot_progress_resume(factory)
    assert fatal_boot_blockers(reports2) == {}
    assert degraded_boot_scopes(reports2) == {}


def test_startup_resume_completes_with_only_awaiting_scope(
        factory, monkeypatch):
    """The Ready gate itself: _run_boot_progress_resume records
    completed (not blocked), which is what lets the finisher
    start observers/outbox and mark ready."""
    session = factory()
    session.add(EvaluationCheckpoint(
        venue=EMPTY_SPOT.venue, market=EMPTY_SPOT.market,
        symbol=EMPTY_SPOT.symbol, generation=1))
    session.commit()
    session.close()

    from capitalguard.interfaces.api import main as api
    from capitalguard.infrastructure.db import uow
    monkeypatch.setattr(uow, "_session_factory", factory)
    api._run_boot_progress_resume()
    state = api.app.state.boot_progress_resume
    assert state["status"] == "completed"
    assert state["degraded_scopes"] == {}
    assert "awaiting_batch" in state["scopes"][
        "binance:Spot:ADAUSDT"]["blockers"]


def test_integrity_blockers_beside_awaiting_stay_fatal():
    def report(blockers):
        return ResumeReport(
            EMPTY_SPOT, 1, (), (), (), (), blockers, None)
    # Exact match only: lookalike codes are not waved through.
    for code in ("awaiting_batch_evil", "awaiting_batch:tampered",
                 "awaiting_frontier"):
        reports = {EMPTY_SPOT.scope: report((code,))}
        assert fatal_boot_blockers(reports) == {
            EMPTY_SPOT.scope: (code,)}
    # Awaiting never masks an integrity/ordering/lease failure
    # named beside it; only the awaiting code is filtered.
    for code in ("event_tampered:3:9", "batch_tampered:3",
                 "anchor_tampered", "tail_batch_deleted:2",
                 "tail_anchor_missing", "unanchored_tail_batch:2",
                 "anchored_head_mismatch:2",
                 "verified_horizon_tampered",
                 "ordering:evaluated>persisted:30>20",
                 "hole:evaluated:11-20:evaluated_gap",
                 "lease_held_by_live_owner:owner_sha256=abc",
                 "resume_failed:OperationalError:08006",
                 "unverified_batch:11-20", "gap:11-20"):
        reports = {EMPTY_SPOT.scope: report(
            ("awaiting_batch", code))}
        assert fatal_boot_blockers(reports) == {
            EMPTY_SPOT.scope: (code,)}, code
        assert degraded_boot_scopes(reports) == {}


def test_deleted_anchored_tail_is_fatal_not_awaiting(factory):
    """End to end: deleting the anchored tail batch must stop
    boot named -- it must not read as awaiting a first batch."""
    session = factory()
    _batch(session, CAUGHT_UP_SPOT, 1, 10, 1)
    # The marker keeps the scope discoverable after the head is
    # deleted (discovery unions heads, progress rows, markers).
    session.add(EvaluationCheckpoint(
        venue=CAUGHT_UP_SPOT.venue, market=CAUGHT_UP_SPOT.market,
        symbol=CAUGHT_UP_SPOT.symbol, interval_start_agg_id=1,
        last_evaluated_agg_id=10, batch_seq=1,
        interval_fingerprint="e" * 64, generation=1))
    session.commit()
    session.query(MarketEventBatchHead).filter_by(
        symbol=CAUGHT_UP_SPOT.symbol).delete()
    session.commit()
    session.close()

    reports = run_boot_progress_resume(factory)
    blockers = reports[CAUGHT_UP_SPOT.scope].blockers
    assert "awaiting_batch" not in blockers
    assert any(b.startswith("tail_batch_deleted:")
               for b in blockers), blockers
    assert fatal_boot_blockers(reports)


def test_tampered_batch_is_fatal_not_awaiting(factory):
    session = factory()
    _batch(session, CAUGHT_UP_SPOT, 1, 10, 1)
    session.commit()
    row = session.query(MarketEventLog).filter_by(
        symbol=CAUGHT_UP_SPOT.symbol).one()
    row.price = "999"
    session.commit()
    session.close()

    reports = run_boot_progress_resume(factory)
    blockers = reports[CAUGHT_UP_SPOT.scope].blockers
    assert "awaiting_batch" not in blockers
    assert any("tampered" in b for b in blockers), blockers
    assert fatal_boot_blockers(reports)
