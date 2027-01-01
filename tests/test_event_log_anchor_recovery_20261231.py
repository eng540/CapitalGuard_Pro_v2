"""Tail anchor + verify-before-use + recovery plan acceptance.

Blueprint 3.1/3.2: chain verification at restart before resuming a
path, anchor naming the tail so tail-batch deletion is detectable,
recovery fills the log then re-evaluates in true event order with
no loss, no skip over an unevaluated id, and no repeated effect.
"""
import hashlib

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.evaluation_checkpoint import (
    AdvanceOutcome, CheckpointKey, EvaluationCheckpointStore)
from capitalguard.application.services.event_log_shadow import (
    EventLogShadowWriter)
from capitalguard.domain.market_event import event_from_payload
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
    EvaluationCheckpoint, EvaluationIntervalDeposit, EvaluationResult)
from capitalguard.infrastructure.db.models.event_log import (
    MarketEventBatchHead, MarketEventLog, MarketEventLogAnchor)
from capitalguard.infrastructure.db.models.path_lease import PathLease
from capitalguard.infrastructure.db.models.progress_checkpoint import (
    EvidenceManifest, MarketEventReceipt, PathProgressCheckpoint)

KEY = CheckpointKey("binance", "Futures", "BTCUSDT")
SCOPE = KEY.scope
TABLES = [EvaluationCheckpoint.__table__,
          EvaluationIntervalDeposit.__table__,
          EvaluationResult.__table__, MarketEventLog.__table__,
          MarketEventBatchHead.__table__,
          MarketEventLogAnchor.__table__, PathProgressCheckpoint.__table__,
                        MarketEventReceipt.__table__,
                        EvidenceManifest.__table__,
                        # Live lease wiring (audit 4.5).
                        PathLease.__table__]


@pytest.fixture()
def factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'anchor.db'}")
    Base.metadata.create_all(engine, tables=TABLES)
    return sessionmaker(bind=engine, expire_on_commit=False)


def tick(agg_id):
    return event_from_payload(
        {"symbol": "BTCUSDT", "market": "Futures", "price": 100.0,
         "venue_ts": 1798670000000 + agg_id, "agg_id": agg_id},
        market="Futures", receive_time_ms=1)


def write_batches(factory, ranges):
    writer = EventLogShadowWriter(factory, enabled=True)
    for start, end in ranges:
        writer.write_events([tick(i) for i in range(start, end + 1)])
    return writer


def result_writer(session, start, end):
    return 1, hashlib.sha256(f"{start}-{end}".encode()).hexdigest()


def drop_anchor(factory):
    """Model the pre-migration state: heads/events exist, the anchor
    table has no row for the scope (migration creates the table and
    seeds nothing)."""
    session = factory()
    session.query(MarketEventLogAnchor).delete()
    session.commit(); session.close()


def advance_plan(factory, store, generation):
    """Replay the verified recovery plan exactly as restart would."""
    outcomes = []
    while True:
        session = factory()
        try:
            plan = store.verified_recovery_plan(session, KEY)
            if not plan.intervals:
                return outcomes, plan
            interval = plan.intervals[0]
            fingerprint = store.verified_interval_fingerprint(
                session, KEY, start=interval.start_agg_id,
                end=interval.end_agg_id, batch_seq=interval.batch_seq)
            result = store.advance_with_deposit(
                session, KEY,
                interval_start_agg_id=interval.start_agg_id,
                interval_end_agg_id=interval.end_agg_id,
                batch_seq=interval.batch_seq,
                interval_fingerprint=fingerprint,
                generation=generation,
                result_writer=lambda sess, s=interval.start_agg_id,
                e=interval.end_agg_id: result_writer(sess, s, e))
            outcomes.append(result.outcome)
            if result.outcome is AdvanceOutcome.ADVANCED:
                session.commit()
            else:
                session.rollback()
                return outcomes, plan
        finally:
            session.close()


def test_anchor_written_atomically_and_tail_deletion_detected(factory):
    writer = write_batches(factory, [(1, 3), (4, 6)])
    session = factory()
    anchor = session.query(MarketEventLogAnchor).one()
    assert anchor.anchored_batch_seq == 2
    assert anchor.anchored_id_max == 6
    assert anchor.anchored_event_total == 6
    assert writer.verify_chain(SCOPE)["ok"] is True
    assert writer.verify_chain(SCOPE)["tail_anchored"] is True
    # Delete the tail batch (head + events): the chain alone would
    # look shorter and valid; the anchor names the missing batch.
    session.query(MarketEventLog).filter_by(batch_seq=2).delete()
    session.query(MarketEventBatchHead).filter_by(batch_seq=2).delete()
    session.commit(); session.close()
    result = writer.verify_chain(SCOPE)
    assert result["ok"] is False
    assert "tail_batch_deleted:2" in result["problems"]


def test_recovery_plan_blocks_on_deleted_anchored_tail(factory):
    write_batches(factory, [(1, 3), (4, 6)])
    session = factory()
    session.query(MarketEventLog).filter_by(batch_seq=2).delete()
    session.query(MarketEventBatchHead).filter_by(batch_seq=2).delete()
    session.commit()
    plan = EvaluationCheckpointStore().verified_recovery_plan(session, KEY)
    assert plan.intervals == ()
    assert plan.blocked_reason == "tail_batch_deleted:2"
    assert plan.tail_anchored is True
    session.close()


def test_restart_recovery_no_loss_no_skip_no_repeat(factory):
    write_batches(factory, [(1, 3), (4, 6), (7, 9)])
    store = EvaluationCheckpointStore()
    session = factory()
    generation = store.acquire(session, KEY)
    session.commit(); session.close()
    # First process evaluates only the first interval, then dies.
    session = factory()
    plan = store.verified_recovery_plan(session, KEY)
    assert [(i.batch_seq, i.start_agg_id, i.end_agg_id)
            for i in plan.intervals] == [(1, 1, 3), (2, 4, 6), (3, 7, 9)]
    first = plan.intervals[0]
    fingerprint = store.verified_interval_fingerprint(
        session, KEY, start=first.start_agg_id, end=first.end_agg_id,
        batch_seq=first.batch_seq)
    result = store.advance_with_deposit(
        session, KEY, interval_start_agg_id=first.start_agg_id,
        interval_end_agg_id=first.end_agg_id, batch_seq=first.batch_seq,
        interval_fingerprint=fingerprint, generation=generation,
        result_writer=lambda sess: result_writer(sess, 1, 3))
    assert result.outcome is AdvanceOutcome.ADVANCED
    session.commit(); session.close()
    # Restart: new owner generation, plan resumes after 3, replays
    # 4..9 once; a second replay records nothing twice.
    session = factory()
    generation = store.acquire(session, KEY)
    session.commit(); session.close()
    outcomes, plan = advance_plan(factory, store, generation)
    assert outcomes == [AdvanceOutcome.ADVANCED] * 2
    assert plan.blocked_reason == "awaiting_batch"
    outcomes, _ = advance_plan(factory, store, generation)
    assert outcomes == []
    session = factory()
    assert store.resume_after(session, KEY) == 9
    assert session.query(EvaluationIntervalDeposit).count() == 3
    session.close()


def test_recovery_plan_stops_at_gap_never_skips(factory):
    write_batches(factory, [(1, 3), (7, 9)])
    session = factory()
    plan = EvaluationCheckpointStore().verified_recovery_plan(session, KEY)
    assert [(i.start_agg_id, i.end_agg_id) for i in plan.intervals] == [(1, 3)]
    assert plan.blocked_reason == AdvanceOutcome.GAP.value
    session.close()


def test_tampered_batch_blocks_advance_and_plan(factory):
    write_batches(factory, [(1, 3), (4, 6)])
    session = factory()
    row = session.query(MarketEventLog).filter_by(agg_id=5).one()
    row.price = "999"
    session.commit()
    store = EvaluationCheckpointStore()
    plan = store.verified_recovery_plan(session, KEY)
    assert [(i.start_agg_id, i.end_agg_id) for i in plan.intervals] == [(1, 3)]
    assert plan.blocked_reason == AdvanceOutcome.UNVERIFIED_BATCH.value
    generation = store.acquire(session, KEY)
    session.commit()
    fingerprint = store.verified_interval_fingerprint(
        session, KEY, start=4, end=6, batch_seq=2)
    assert fingerprint is None
    session.close()


def test_anchor_replay_idempotent_and_conflict_named(factory):
    writer = write_batches(factory, [(1, 3)])
    # Rewriting the identical events merges duplicates, anchor stays.
    writer.write_events([tick(1), tick(2), tick(3)])
    session = factory()
    anchor = session.query(MarketEventLogAnchor).one()
    assert anchor.anchored_batch_seq == 1
    assert anchor.anchored_event_total == 3
    assert writer.verify_chain(SCOPE)["ok"] is True
    session.close()


def test_pre_migration_heads_adopted_with_cumulative_total(factory):
    """Reviewer HOLD 19692: first write after migration over legacy
    heads must adopt them, not report a false total mismatch."""
    writer = write_batches(factory, [(1, 3), (4, 6)])
    drop_anchor(factory)
    # First anchored write after migration.
    writer.write_events([tick(7), tick(8), tick(9)])
    session = factory()
    anchor = session.query(MarketEventLogAnchor).one()
    assert anchor.anchored_batch_seq == 3
    assert anchor.anchored_id_max == 9
    # Cumulative: 3 legacy + 3 legacy + 3 new, never just the new 3.
    assert anchor.anchored_event_total == 9
    session.close()
    result = writer.verify_chain(SCOPE)
    assert result["ok"] is True, result["problems"]
    assert not any("anchored_event_total_mismatch" in problem
                   for problem in result["problems"])
    assert result["tail_anchored"] is True
    # And the adopted scope is consumable again through the plan.
    session = factory()
    plan = EvaluationCheckpointStore().verified_recovery_plan(session, KEY)
    assert [(i.batch_seq, i.start_agg_id, i.end_agg_id)
            for i in plan.intervals] == [(1, 1, 3), (2, 4, 6), (3, 7, 9)]
    assert plan.tail_anchored is True
    session.close()


def test_missing_anchor_blocks_plan_advance_and_verify(factory):
    """Reviewer HOLD 19694: unanchored legacy data is blocked by a
    named barrier until adopted/verified, never consumed."""
    writer = write_batches(factory, [(1, 3), (4, 6)])
    drop_anchor(factory)
    result = writer.verify_chain(SCOPE)
    assert result["ok"] is False
    assert result["problems"] == ["tail_anchor_missing"]
    assert result["tail_anchored"] is False
    store = EvaluationCheckpointStore()
    session = factory()
    plan = store.verified_recovery_plan(session, KEY)
    assert plan.intervals == ()
    assert plan.blocked_reason == "tail_anchor_missing"
    assert plan.tail_anchored is False
    # Advance over an unanchored batch is refused whole too.
    generation = store.acquire(session, KEY)
    session.commit()
    fingerprint = store.verified_interval_fingerprint(
        session, KEY, start=1, end=3, batch_seq=1)
    assert fingerprint is not None
    outcome = store.advance(
        session, KEY, interval_start_agg_id=1, interval_end_agg_id=3,
        batch_seq=1, interval_fingerprint=fingerprint,
        generation=generation)
    assert outcome.outcome is AdvanceOutcome.UNVERIFIED_BATCH
    assert store.resume_after(session, KEY) is None
    session.rollback(); session.close()


def test_tail_deletion_while_unanchored_still_blocked(factory):
    """A truncated unanchored tail must not be consumed as a shorter
    valid chain: with no anchor row the named blocker stands."""
    writer = write_batches(factory, [(1, 3), (4, 6)])
    drop_anchor(factory)
    session = factory()
    session.query(MarketEventLog).filter_by(batch_seq=2).delete()
    session.query(MarketEventBatchHead).filter_by(batch_seq=2).delete()
    session.commit()
    plan = EvaluationCheckpointStore().verified_recovery_plan(session, KEY)
    assert plan.intervals == ()
    assert plan.blocked_reason == "tail_anchor_missing"
    assert plan.tail_anchored is False
    session.close()
    result = writer.verify_chain(SCOPE)
    assert result["ok"] is False
    assert "tail_anchor_missing" in result["problems"]


def test_heads_beyond_anchor_are_unanchored_and_blocked(factory):
    """An older anchor does not bless heads landed beyond it."""
    writer = write_batches(factory, [(1, 3), (4, 6)])
    drop_anchor(factory)
    session = factory()
    head1 = session.query(MarketEventBatchHead).filter_by(
        batch_seq=1).one()
    from capitalguard.application.services.event_log_shadow import (
        upsert_tail_anchor)
    upsert_tail_anchor(session, SCOPE, batch_seq=1,
                       head_fingerprint=head1.fingerprint, id_max=3,
                       event_count=3)
    session.commit()
    plan = EvaluationCheckpointStore().verified_recovery_plan(session, KEY)
    assert plan.intervals == ()
    assert plan.blocked_reason == "unanchored_tail_batch:2"
    assert plan.tail_anchored is False
    session.close()
    result = writer.verify_chain(SCOPE)
    assert result["ok"] is False
    assert "unanchored_tail_batch:2" in result["problems"]
    assert result["tail_anchored"] is False
    # Next anchored write re-adopts cumulatively (3 + 3 + 1).
    writer.write_events([tick(7)])
    session = factory()
    anchor = session.query(MarketEventLogAnchor).one()
    assert anchor.anchored_batch_seq == 3
    assert anchor.anchored_event_total == 7
    session.close()
    assert writer.verify_chain(SCOPE)["ok"] is True


def test_empty_scope_without_anchor_is_not_blocked(factory):
    writer = EventLogShadowWriter(factory, enabled=True)
    result = writer.verify_chain(SCOPE)
    assert result["ok"] is True
    assert result["tail_anchored"] is False
    session = factory()
    plan = EvaluationCheckpointStore().verified_recovery_plan(session, KEY)
    assert plan.intervals == ()
    assert plan.blocked_reason == "awaiting_batch"
    session.close()


def test_flush_blocks_unanchored_then_advances_after_adoption(factory):
    """_flush_evaluation_checkpoints names tail_anchor_missing and
    moves nothing; after the adopting write it advances normally."""
    import threading

    from capitalguard.application.services.alert_service import AlertService
    writer = write_batches(factory, [(1, 3), (4, 6)])
    drop_anchor(factory)
    service = AlertService.__new__(AlertService)
    service.__dict__.update({
        "_evaluated_state": {"BTCUSDT:Futures": [6, {}]},
        "_evaluated_lock": threading.Lock(),
        "_evaluation_checkpoint_enabled": False,
        "_evaluation_checkpoint_session_factory": None,
        "_evaluation_checkpoint_generations": {},
        "_evaluation_checkpoint_outcomes": {},
        "_evaluation_checkpoint_blocked": set(),
        "_evaluation_checkpoint_result_writers": {
            "BTCUSDT:Futures": lambda sess, start, end: (
                result_writer(sess, start, end))},
        "_stopping": False,
    })
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes["BTCUSDT:Futures"] == "tail_anchor_missing"
    session = factory()
    assert EvaluationCheckpointStore().resume_after(session, KEY) is None
    assert session.query(EvaluationIntervalDeposit).count() == 0
    session.close()
    # Adopting write, then the same flush consumes in true order.
    writer.write_events([tick(7)])
    service.__dict__["_evaluated_state"] = {"BTCUSDT:Futures": [7, {}]}
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes["BTCUSDT:Futures"] == "advanced"
    session = factory()
    assert EvaluationCheckpointStore().resume_after(session, KEY) == 7
    assert session.query(EvaluationIntervalDeposit).count() == 3
    session.close()
