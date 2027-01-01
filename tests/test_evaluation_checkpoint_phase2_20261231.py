"""Architecture phase 2 acceptance: durable checkpoints, restart resume.

Covers blueprint 6.5 continuity outcomes that belong to the marker, plus
the reviewer HOLD on the first head: first-acquisition concurrency, exact
generation token (future rejected), explicit acquisition, idempotent
identity on start+end+batch+fingerprint, phase-1 batch verification,
model registration, a single Alembic head chained after phase 1, and the
store wired into AlertService's evaluated-frontier path.
"""
import ast
import threading
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.evaluation_checkpoint import (
    AdvanceOutcome,
    CheckpointKey,
    EvaluationCheckpointStore,
)
from capitalguard.domain.market_event import MarketEvent, batch_fingerprint
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
    EvaluationCheckpoint, EvaluationIntervalDeposit, EvaluationResult,
)
from capitalguard.infrastructure.db.models.event_log import (
    MarketEventBatchHead,
    MarketEventLog,
    MarketEventLogAnchor,
)
from capitalguard.infrastructure.db.models.path_lease import PathLease
from capitalguard.infrastructure.db.models.progress_checkpoint import (
    EvidenceManifest, MarketEventReceipt, PathProgressCheckpoint)

KEY = CheckpointKey("binance", "Futures", "BTCUSDT")
TABLES = [EvaluationCheckpoint.__table__,
          EvaluationIntervalDeposit.__table__,
          EvaluationResult.__table__, MarketEventLog.__table__,
          MarketEventBatchHead.__table__,
          MarketEventLogAnchor.__table__,
          PathProgressCheckpoint.__table__,
          MarketEventReceipt.__table__, EvidenceManifest.__table__,
          # Live lease wiring: symbol workers acquire path_leases
          # before evaluating/flushing (audit 4.5).
          PathLease.__table__]


@pytest.fixture(autouse=True)
def _reset_tick_context():
    """Tick context is process state: never leak it between tests
    (a leaked staged interval suppresses another test's buffered
    evaluated row for the same bounds)."""
    from capitalguard.application.services import alert_service as mod
    mod._TICK_CONTEXT.set(None)
    yield
    mod._TICK_CONTEXT.set(None)


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "checkpoints.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine, tables=TABLES)
    engine.dispose()
    return path


def open_session(db_path):
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"timeout": 30})
    return engine, sessionmaker(bind=engine, expire_on_commit=False)()


def ensure_batch(session, start, end, batch_seq=None, key=KEY):
    """One verified phase-1 batch: a single window row covering [start,end]."""
    batch_seq = end if batch_seq is None else batch_seq
    existing = (session.query(MarketEventBatchHead)
                .filter_by(venue=key.venue, market=key.market,
                           symbol=key.symbol, batch_seq=batch_seq).first())
    if existing is not None:
        return batch_seq
    event = MarketEvent(
        venue=key.venue, market=key.market, symbol=key.symbol, agg_id=end,
        price="100", qty="1", event_time_ms=1000, receive_time_ms=1000,
        source="live", sequence_state="window", window_n=end - start + 1,
        low="99", high="101", event_time_end_ms=1000, legs_json=None)
    session.add(MarketEventLog(
        venue=key.venue, market=key.market, symbol=key.symbol, agg_id=end,
        price="100", qty="1", event_time_ms=1000, receive_time_ms=1000,
        sources="live", sequence_state="window", window_n=end - start + 1,
        low="99", high="101", event_time_end_ms=1000, legs_json=None,
        fingerprint=event.fingerprint(), batch_seq=batch_seq, position=0))
    previous = (session.query(MarketEventBatchHead)
                .filter_by(venue=key.venue, market=key.market,
                           symbol=key.symbol)
                .filter(MarketEventBatchHead.batch_seq < batch_seq)
                .order_by(MarketEventBatchHead.batch_seq.desc()).first())
    prev_fp = previous.fingerprint if previous is not None else ""
    head_fp = batch_fingerprint(
        scope=key.scope, batch_seq=batch_seq, id_min=start, id_max=end,
        event_fingerprints=[event.fingerprint()],
        prev_fingerprint=prev_fp)
    session.add(MarketEventBatchHead(
        venue=key.venue, market=key.market, symbol=key.symbol,
        batch_seq=batch_seq, id_min=start, id_max=end, event_count=1,
        fingerprint=head_fp,
        prev_fingerprint=prev_fp))
    session.flush()
    # A batch as the production writer lands it: tail anchor in the
    # same transaction.  Heads seeded without an anchor are the
    # blocked pre-anchor legacy state (tail_anchor_missing), which
    # the anchor-recovery tests exercise explicitly.
    from capitalguard.application.services.event_log_shadow import (
        upsert_tail_anchor)
    upsert_tail_anchor(session, key.scope, batch_seq=batch_seq,
                       head_fingerprint=head_fp, id_max=end,
                       event_count=1)
    session.flush()
    return batch_seq


def _write_result(session, start, end):
    """Actual effect write in the checkpoint transaction: one durable
    row keyed by the interval end, fingerprinted."""
    import hashlib
    session.add(MarketEventBatchHead(
        venue="effect", market="Futures", symbol="BTCUSDT",
        batch_seq=end, id_min=start, id_max=end, event_count=1,
        fingerprint=hashlib.sha256(f"{start}-{end}".encode()).hexdigest(),
        prev_fingerprint=""))
    session.flush()
    return 1, hashlib.sha256(f"{start}-{end}".encode()).hexdigest()


def advance(store, session, start, end, generation=1, fingerprint=None,
            batch_seq=None, create_batch=True, key=KEY):
    if create_batch:
        batch_seq = ensure_batch(session, start, end, batch_seq, key)
    if fingerprint is None:
        fingerprint = store.verified_interval_fingerprint(
            session, key, start=start, end=end, batch_seq=batch_seq) or "0" * 64
    return store.advance(
        session, key, interval_start_agg_id=start, interval_end_agg_id=end,
        batch_seq=batch_seq, interval_fingerprint=fingerprint,
        generation=generation)


def acquired(store, session):
    generation = store.acquire(session, KEY)
    session.commit()
    return generation


def test_restart_resumes_after_last_evaluated(db_path):
    store = EvaluationCheckpointStore()
    engine, session = open_session(db_path)
    assert store.resume_after(session, KEY) is None
    gen = acquired(store, session)
    assert advance(store, session, 100, 199, gen).outcome is AdvanceOutcome.ADVANCED
    session.commit(); session.close(); engine.dispose()
    engine, session = open_session(db_path)
    assert store.resume_after(session, KEY) == 199
    gen = acquired(store, session)
    assert advance(store, session, 200, 299, gen).outcome is AdvanceOutcome.ADVANCED
    session.commit(); session.close(); engine.dispose()


def test_three_restarts_during_catchup_no_loss_no_duplicate(db_path):
    store = EvaluationCheckpointStore()
    start = 1000
    for _ in range(3):
        engine, session = open_session(db_path)
        resume = store.resume_after(session, KEY)
        nxt = start if resume is None else resume + 1
        gen = acquired(store, session)
        assert advance(store, session, nxt, nxt + 99, gen).outcome is AdvanceOutcome.ADVANCED
        session.commit(); session.close(); engine.dispose()
    engine, session = open_session(db_path)
    assert store.resume_after(session, KEY) == 1299
    session.close(); engine.dispose()


def test_crash_before_commit_replays_idempotently(db_path):
    store = EvaluationCheckpointStore()
    engine, session = open_session(db_path)
    gen = acquired(store, session)
    advance(store, session, 100, 199, gen)
    session.rollback(); session.close(); engine.dispose()
    engine, session = open_session(db_path)
    assert store.resume_after(session, KEY) is None
    assert advance(store, session, 100, 199, gen).outcome is AdvanceOutcome.ADVANCED
    session.commit()
    again = advance(store, session, 100, 199, gen)
    assert again.outcome is AdvanceOutcome.ALREADY_RECORDED
    assert again.last_evaluated_agg_id == 199
    session.close(); engine.dispose()


def test_gap_never_moves_marker(db_path):
    store = EvaluationCheckpointStore()
    engine, session = open_session(db_path)
    gen = acquired(store, session)
    advance(store, session, 100, 199, gen); session.commit()
    result = advance(store, session, 300, 399, gen)
    assert result.outcome is AdvanceOutcome.GAP
    assert result.last_evaluated_agg_id == 199
    session.rollback(); session.close(); engine.dispose()


def test_conflicting_fingerprint_rejected(db_path):
    store = EvaluationCheckpointStore()
    engine, session = open_session(db_path)
    gen = acquired(store, session)
    advance(store, session, 100, 199, gen); session.commit()
    result = advance(store, session, 100, 199, gen, fingerprint="f" * 64)
    assert result.outcome is AdvanceOutcome.CONFLICT
    assert store.resume_after(session, KEY) == 199
    session.rollback(); session.close(); engine.dispose()


def test_stale_generation_fenced_after_transfer(db_path):
    store = EvaluationCheckpointStore()
    engine, session = open_session(db_path)
    gen1 = acquired(store, session)
    advance(store, session, 100, 199, gen1); session.commit()
    gen2 = acquired(store, session)
    assert gen2 == gen1 + 1
    stale = advance(store, session, 200, 299, gen1)
    assert stale.outcome is AdvanceOutcome.STALE_GENERATION
    assert store.resume_after(session, KEY) == 199
    session.rollback()
    assert advance(store, session, 200, 299, gen2).outcome is AdvanceOutcome.ADVANCED
    session.commit(); session.close(); engine.dispose()


def test_paths_are_isolated(db_path):
    store = EvaluationCheckpointStore()
    engine, session = open_session(db_path)
    gen = acquired(store, session)
    advance(store, session, 100, 199, gen); session.commit()
    other = CheckpointKey("binance", "Futures", "ETHUSDT")
    assert store.resume_after(session, other) is None
    assert store.resume_after(
        session, CheckpointKey("BINANCE", "futures", "btcusdt")) == 199
    session.close(); engine.dispose()


def test_first_acquisition_race_no_collision(db_path):
    """Two workers racing the first acquire get tokens 1 and 2, no error."""
    store = EvaluationCheckpointStore()
    barrier = threading.Barrier(2)
    results, errors = [], []

    def racer():
        engine, session = open_session(db_path)
        try:
            barrier.wait(timeout=10)
            results.append(store.acquire(session, KEY))
            session.commit()
        except Exception as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)
            session.rollback()
        finally:
            session.close(); engine.dispose()

    threads = [threading.Thread(target=racer) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert errors == []
    assert sorted(results) == [1, 2]


def test_advance_requires_acquisition_and_exact_generation(db_path):
    store = EvaluationCheckpointStore()
    engine, session = open_session(db_path)
    # No implicit ownership creation on advance.
    result = advance(store, session, 100, 199, generation=1)
    assert result.outcome is AdvanceOutcome.NOT_ACQUIRED
    session.rollback()
    gen = acquired(store, session)
    # A future token was never issued: rejected like a stale one.
    future = advance(store, session, 100, 199, generation=gen + 5)
    assert future.outcome is AdvanceOutcome.STALE_GENERATION
    assert store.resume_after(session, KEY) is None
    session.rollback(); session.close(); engine.dispose()


def test_idempotent_identity_includes_start_and_batch(db_path):
    store = EvaluationCheckpointStore()
    engine, session = open_session(db_path)
    gen = acquired(store, session)
    advance(store, session, 100, 199, gen); session.commit()
    recorded_fp = store.get(session, KEY).interval_fingerprint
    # Same end, different start: conflict (identity checked before batch).
    other_start = advance(store, session, 150, 199, gen, batch_seq=199,
                          fingerprint=recorded_fp, create_batch=False)
    assert other_start.outcome is AdvanceOutcome.CONFLICT
    session.rollback()
    # Same start/end, different batch: conflict.
    other_batch = advance(store, session, 100, 199, gen, batch_seq=778,
                          fingerprint=recorded_fp, create_batch=False)
    assert other_batch.outcome is AdvanceOutcome.CONFLICT
    assert store.resume_after(session, KEY) == 199
    session.rollback(); session.close(); engine.dispose()


def test_unverified_or_tampered_batch_never_advances(db_path):
    store = EvaluationCheckpointStore()
    engine, session = open_session(db_path)
    gen = acquired(store, session)
    # No phase-1 batch head at all.
    missing = advance(store, session, 100, 199, gen, batch_seq=4242,
                      create_batch=False, fingerprint="a" * 64)
    assert missing.outcome is AdvanceOutcome.UNVERIFIED_BATCH
    session.rollback()
    # Batch exists but its head fingerprint was tampered with.
    ensure_batch(session, 100, 199)
    head = session.query(MarketEventBatchHead).one()
    head.fingerprint = "b" * 64
    session.flush()
    tampered = advance(store, session, 100, 199, gen, fingerprint="a" * 64)
    assert tampered.outcome is AdvanceOutcome.UNVERIFIED_BATCH
    assert store.resume_after(session, KEY) is None
    session.rollback(); session.close(); engine.dispose()


def test_model_registered_and_single_alembic_head():
    from capitalguard.infrastructure.db import models
    assert models.EvaluationCheckpoint is EvaluationCheckpoint
    assert "evaluation_checkpoints" in Base.metadata.tables
    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    revisions, downs = {}, set()
    for path in versions.glob("*.py"):
        tree = ast.parse(path.read_text())
        values = {}
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                    and isinstance(node.targets[0], ast.Name) \
                    and node.targets[0].id in ("revision", "down_revision"):
                values[node.targets[0].id] = ast.literal_eval(node.value)
        if "revision" in values:
            revisions[values["revision"]] = values.get("down_revision")
            down = values.get("down_revision")
            for parent in (down if isinstance(down, (list, tuple)) else [down]):
                if parent:
                    downs.add(parent)
    heads = set(revisions) - downs
    assert heads == {"20261231_progress_checkpoints"}
    assert revisions["20261231_evaluation_checkpoints"] == \
        "20261231_market_event_log"


def test_alert_service_wires_checkpoint_to_evaluated_frontier(db_path):
    """The store is wired: evaluated frontier + verified batch -> marker."""
    from capitalguard.application.services.alert_service import AlertService
    engine, session = open_session(db_path)
    ensure_batch(session, 100, 199)
    session.commit(); session.close(); engine.dispose()

    service = AlertService.__new__(AlertService)
    service.__dict__.update({
        "_evaluated_state": {"BTCUSDT:Futures": [99, {}]},
        "_evaluated_lock": threading.Lock(),
        "_evaluation_checkpoint_enabled": False,  # flush driven directly
        "_evaluation_checkpoint_session_factory": None,
        "_evaluation_checkpoint_generations": {},
        "_evaluation_checkpoint_outcomes": {},
        "_evaluation_checkpoint_blocked": set(),
        "_evaluation_checkpoint_result_writers": {
            "BTCUSDT:Futures": lambda sess, start, end: (
                _write_result(sess, start, end))},
        "_stopping": False,
    })
    factory_engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"timeout": 30})
    factory = sessionmaker(bind=factory_engine, expire_on_commit=False)
    service._note_evaluated_interval("BTCUSDT:Futures", 100, 199)
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes["BTCUSDT:Futures"] == "advanced"
    # Second flush is idempotent at the frontier, marker unmoved.
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes["BTCUSDT:Futures"] == "already_recorded"
    check = factory()
    store = EvaluationCheckpointStore()
    assert store.resume_after(check, KEY) == 199
    row = store.get(check, KEY)
    assert row.interval_start_agg_id == 100
    assert row.batch_seq == 199
    check.close(); factory_engine.dispose()


def test_postgresql_atomic_deposit_and_fencing(tmp_path):
    """Real PostgreSQL: deposit+marker commit or roll back together,
    and a stale generation is fenced under SELECT ... FOR UPDATE."""
    pgserver = pytest.importorskip("pgserver")
    server = pgserver.get_server(str(tmp_path / "pgdata"))
    try:
        engine = create_engine(server.get_uri())
        Base.metadata.create_all(engine, tables=TABLES)
        factory = sessionmaker(bind=engine, expire_on_commit=False)
        store = EvaluationCheckpointStore()
        session = factory()
        generation = store.acquire(session, KEY)
        ensure_batch(session, 1, 10, batch_seq=1)
        session.commit()
        fingerprint = store.verified_interval_fingerprint(
            session, KEY, start=1, end=10, batch_seq=1)
        # Rollback: neither marker nor deposit survives.
        result = store.advance_with_deposit(
            session, KEY, interval_start_agg_id=1,
            interval_end_agg_id=10, batch_seq=1,
            interval_fingerprint=fingerprint, generation=generation,
            result_writer=lambda sess: _write_result(sess, 1, 10))
        assert result.outcome is AdvanceOutcome.ADVANCED
        session.rollback()
        assert store.resume_after(session, KEY) is None
        assert session.query(EvaluationIntervalDeposit).count() == 0
        # Commit: both survive together.
        result = store.advance_with_deposit(
            session, KEY, interval_start_agg_id=1,
            interval_end_agg_id=10, batch_seq=1,
            interval_fingerprint=fingerprint, generation=generation,
            result_writer=lambda sess: _write_result(sess, 1, 10))
        assert result.outcome is AdvanceOutcome.ADVANCED
        session.commit()
        assert store.resume_after(session, KEY) == 10
        assert session.query(EvaluationIntervalDeposit).count() == 1
        # Ownership transfer fences the old generation on PostgreSQL.
        other = factory()
        new_generation = store.acquire(other, KEY)
        other.commit()
        assert new_generation == generation + 1
        stale = store.advance_with_deposit(
            session, KEY, interval_start_agg_id=11,
            interval_end_agg_id=20, batch_seq=2,
            interval_fingerprint="x" * 64, generation=generation,
            result_writer=lambda sess: _write_result(sess, 11, 20))
        assert stale.outcome is AdvanceOutcome.STALE_GENERATION
        session.rollback()
        # Generation fence inside the RESULT transaction itself
        # (blueprint 3.3): the stale worker cannot even stage a
        # result row, and the current owner's staging holds the
        # checkpoint row lock so a concurrent ownership transfer
        # serializes behind its commit instead of slipping between
        # the check and the commit.
        from capitalguard.application.services.evaluation_checkpoint import (
            StaleGenerationError, stage_result_rows)
        transition = [{
            "transition_key": "recommendation_event:99",
            "subject_type": "recommendation", "subject_id": 7,
            "event_id": 99, "action": "FINAL_CLOSE",
            "result_status": "CLOSED", "payload": {}}]
        with pytest.raises(StaleGenerationError):
            stage_result_rows(
                session, KEY, agg_start=11, agg_end=20,
                transitions=transition, generation=generation)
        session.rollback()
        assert session.query(EvaluationResult).count() == 0
        rows = stage_result_rows(
            session, KEY, agg_start=11, agg_end=20,
            transitions=transition, generation=new_generation)
        assert rows[0].generation == new_generation
        transferred = []

        def _transfer():
            sess = factory()
            try:
                transferred.append(store.acquire(sess, KEY))
                sess.commit()
            finally:
                sess.close()

        thread = threading.Thread(target=_transfer)
        thread.start()
        thread.join(timeout=1.0)
        assert thread.is_alive()  # blocked on the result txn's lock
        session.commit()  # result row lands, lock releases
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert transferred == [new_generation + 1]
        assert session.query(EvaluationResult).count() == 1
        session.close(); other.close(); engine.dispose()
    finally:
        server.cleanup()


def test_deposit_without_result_writer_refused(db_path):
    store = EvaluationCheckpointStore()
    engine, session = open_session(db_path)
    gen = acquired(store, session)
    ensure_batch(session, 1, 10, batch_seq=1)
    session.commit()
    fingerprint = store.verified_interval_fingerprint(
        session, KEY, start=1, end=10, batch_seq=1)
    result = store.advance_with_deposit(
        session, KEY, interval_start_agg_id=1, interval_end_agg_id=10,
        batch_seq=1, interval_fingerprint=fingerprint, generation=gen)
    assert result.outcome is AdvanceOutcome.RESULT_WRITER_REQUIRED
    session.rollback()
    assert store.resume_after(session, KEY) is None
    assert session.query(EvaluationIntervalDeposit).count() == 0
    session.close(); engine.dispose()


def test_result_and_marker_commit_or_roll_back_together(db_path):
    store = EvaluationCheckpointStore()
    engine, session = open_session(db_path)
    gen = acquired(store, session)
    ensure_batch(session, 1, 10, batch_seq=1)
    session.commit()
    fingerprint = store.verified_interval_fingerprint(
        session, KEY, start=1, end=10, batch_seq=1)
    kwargs = dict(interval_start_agg_id=1, interval_end_agg_id=10,
                  batch_seq=1, interval_fingerprint=fingerprint,
                  generation=gen,
                  result_writer=lambda sess: _write_result(sess, 1, 10))
    assert store.advance_with_deposit(
        session, KEY, **kwargs).outcome is AdvanceOutcome.ADVANCED
    session.rollback()  # effect row, deposit and marker all vanish
    assert store.resume_after(session, KEY) is None
    assert session.query(EvaluationIntervalDeposit).count() == 0
    assert session.query(MarketEventBatchHead).filter_by(
        venue="effect").count() == 0
    assert store.advance_with_deposit(
        session, KEY, **kwargs).outcome is AdvanceOutcome.ADVANCED
    session.commit()
    deposit = session.query(EvaluationIntervalDeposit).one()
    assert deposit.result_count == 1
    assert deposit.result_fingerprint
    assert store.resume_after(session, KEY) == 10
    session.close(); engine.dispose()


def test_overlapping_batch_above_marker_named(db_path):
    """Batch [90,110] with marker 100: suffix consumed, overlap named."""
    from capitalguard.application.services.alert_service import AlertService
    engine, session = open_session(db_path)
    ensure_batch(session, 1, 100, batch_seq=1)
    ensure_batch(session, 90, 110, batch_seq=2)
    session.commit(); session.close(); engine.dispose()
    service = AlertService.__new__(AlertService)
    service.__dict__.update({
        "_evaluated_state": {"BTCUSDT:Futures": [110, {}]},
        "_evaluated_lock": threading.Lock(),
        "_evaluation_checkpoint_enabled": False,
        "_evaluation_checkpoint_session_factory": None,
        "_evaluation_checkpoint_generations": {},
        "_evaluation_checkpoint_outcomes": {},
        "_evaluation_checkpoint_blocked": set(),
        "_evaluation_checkpoint_result_writers": {
            "BTCUSDT:Futures": lambda sess, start, end: (
                _write_result(sess, start, end))},
        "_stopping": False,
    })
    factory_engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"timeout": 30})
    factory = sessionmaker(bind=factory_engine, expire_on_commit=False)
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes["BTCUSDT:Futures"] == \
        "advanced:overlap_batch:2:90-100"
    check = factory()
    assert EvaluationCheckpointStore().resume_after(check, KEY) == 110
    deposits = check.query(EvaluationIntervalDeposit).order_by(
        EvaluationIntervalDeposit.interval_end_agg_id).all()
    assert [(d.interval_start_agg_id, d.interval_end_agg_id)
            for d in deposits] == [(1, 100), (101, 110)]
    check.close(); factory_engine.dispose()


def _real_service(db_path):
    """AlertService with NO injected result writer: production default."""
    from capitalguard.application.services.alert_service import AlertService
    service = AlertService.__new__(AlertService)
    service.__dict__.update({
        "_evaluated_state": {},
        "_evaluated_lock": threading.Lock(),
        "_evaluation_checkpoint_enabled": False,
        "_evaluation_checkpoint_session_factory": None,
        "_evaluation_checkpoint_generations": {},
        "_evaluation_checkpoint_outcomes": {},
        "_evaluation_checkpoint_blocked": set(),
        "_evaluation_checkpoint_result_writers": {},
        "_evaluation_result_buffer": {},
        "_stopping": False,
        "streamer": None,
        "_bg_loop": None,
        "_bg_thread": None,
    })
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"timeout": 30})
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    return service, factory, engine


def _stage_two_transitions(service, factory):
    """Two lifecycle transitions in one tick, staged as two actual
    result rows inside their lifecycle transaction (one commit)."""
    from types import SimpleNamespace
    from capitalguard.application.services import alert_service as mod
    service.__dict__["_evaluation_checkpoint_enabled"] = True
    service.__dict__["_evaluation_checkpoint_session_factory"] = factory
    mod._TICK_CONTEXT.set({"key": "BTCUSDT:Futures", "agg_start": 100,
                           "agg_end": 199, "transitions": []})
    session = factory()
    obj = SimpleNamespace(asset="BTCUSDT", market="Futures")
    staged = service.stage_tick_results(session, obj, [
        {"transition_key": "recommendation_event:11",
         "subject_type": "recommendation", "subject_id": 7,
         "event_id": 11, "action": "ACTIVATED",
         "result_status": "ACTIVE", "payload": {"price": "100"}},
        {"transition_key": "recommendation_event:12",
         "subject_type": "recommendation", "subject_id": 8,
         "event_id": 12, "action": "TP1_HIT",
         "result_status": "ACTIVE", "payload": {"price": "101"}},
    ])
    assert staged == 2
    session.commit(); session.close()
    # Flush is driven directly below (or the process "crashes"):
    # end the coalescing thread the acquisition started, without
    # releasing the lease, so it cannot race the direct flush,
    # release the lease the crash case relies on standing, or leak
    # committing into later tests. Production scheduling unchanged.
    service.__dict__["_evaluation_checkpoint_enabled"] = False
    service._stopping = True
    wake = service.__dict__.get("_evaluation_checkpoint_wake")
    if wake is not None:
        wake.set()
    assert service._join_evaluation_checkpoint_thread(10.0)


def test_production_result_writer_moves_checkpoint_in_periodic_flush(db_path):
    """No injection, no merged receipt: two transitions in one tick
    are two actual result rows, linked atomically with deposit and
    marker in the periodic flush transaction."""
    engine, session = open_session(db_path)
    ensure_batch(session, 100, 199, batch_seq=1)
    session.commit(); session.close(); engine.dispose()
    service, factory, fengine = _real_service(db_path)
    _stage_two_transitions(service, factory)
    service._note_evaluated_interval("BTCUSDT:Futures", 100, 199)
    # Staged transitions are the results: no evaluated receipt buffered.
    assert service.__dict__["_evaluation_result_buffer"].get(
        "BTCUSDT:Futures", []) == []
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes["BTCUSDT:Futures"] == "advanced"
    check = factory()
    assert EvaluationCheckpointStore().resume_after(check, KEY) == 199
    rows = check.query(EvaluationResult).order_by(
        EvaluationResult.event_id).all()
    assert [(r.subject_id, r.event_id, r.action, r.result_status,
             r.checkpoint_batch_seq) for r in rows] == [
        (7, 11, "ACTIVATED", "ACTIVE", 1),
        (8, 12, "TP1_HIT", "ACTIVE", 1)]
    deposit = check.query(EvaluationIntervalDeposit).one()
    assert deposit.result_count == 2
    assert deposit.result_fingerprint
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes["BTCUSDT:Futures"] == "already_recorded"
    assert check.query(EvaluationResult).count() == 2
    check.close(); fengine.dispose()


def test_real_result_atomicity_failed_commit_retains_buffer(db_path):
    """Commit failure: no result row, no deposit, no marker; buffer
    kept and the retry deposits exactly once."""
    engine, session = open_session(db_path)
    ensure_batch(session, 100, 199, batch_seq=1)
    session.commit(); session.close(); engine.dispose()
    service, factory, fengine = _real_service(db_path)
    service._note_evaluated_interval("BTCUSDT:Futures", 100, 199)
    calls = {"n": 0}

    def flaky_factory():
        sess = factory()
        real_commit = sess.commit

        def commit():
            calls["n"] += 1
            if calls["n"] == 2:  # acquire commits, deposit commit fails
                raise RuntimeError("commit failed")
            return real_commit()
        sess.commit = commit
        return sess

    outcomes = service._flush_evaluation_checkpoints(flaky_factory)
    assert outcomes["BTCUSDT:Futures"].startswith("error:")
    check = factory()
    assert EvaluationCheckpointStore().resume_after(check, KEY) is None
    assert check.query(EvaluationResult).count() == 0
    assert check.query(EvaluationIntervalDeposit).count() == 0
    check.close()
    buffered = service.__dict__["_evaluation_result_buffer"][
        "BTCUSDT:Futures"]
    assert [(r["agg_start"], r["agg_end"], r["action"])
            for r in buffered] == [(100, 199, "evaluated")]
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes["BTCUSDT:Futures"] == "advanced"
    check = factory()
    assert EvaluationCheckpointStore().resume_after(check, KEY) == 199
    assert check.query(EvaluationResult).count() == 1
    check.close(); fengine.dispose()


def test_multi_gap_partial_fill_confirms_only_contiguous(db_path):
    """Three evaluated islands, two gaps: partial fills confirm only
    the contiguous prefix; the checkpoint never jumps a gap."""
    engine, session = open_session(db_path)
    for seq, (s, e) in enumerate(
            [(100, 199), (200, 299), (300, 399), (400, 499), (500, 599)], 1):
        ensure_batch(session, s, e, batch_seq=seq)
    session.commit(); session.close(); engine.dispose()
    service, factory, fengine = _real_service(db_path)
    key = "BTCUSDT:Futures"
    for s, e in [(100, 199), (300, 399), (500, 599)]:
        service._note_evaluated_interval(key, s, e)
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes[key] == "advanced"
    check = factory()
    assert EvaluationCheckpointStore().resume_after(check, KEY) == 199
    # Only the contiguous island's row is deposited/linked; rows for
    # islands beyond the gaps are not confirmed early.
    rows = check.query(EvaluationResult).all()
    assert [(r.agg_start, r.checkpoint_batch_seq) for r in rows] == [
        (100, 1)]
    check.close()
    # Partial fill of the first gap confirms through the second island.
    service._note_evaluated_interval(key, 200, 299)
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes[key] == "advanced"
    check = factory()
    assert EvaluationCheckpointStore().resume_after(check, KEY) == 399
    assert check.query(EvaluationResult).count() == 3
    check.close()
    # Second gap still open: no advance past it.
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes[key] == "already_recorded"
    service._note_evaluated_interval(key, 400, 499)
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes[key] == "advanced"
    check = factory()
    assert EvaluationCheckpointStore().resume_after(check, KEY) == 599
    assert check.query(EvaluationResult).count() == 5
    assert check.query(EvaluationResult).filter(
        EvaluationResult.checkpoint_batch_seq.is_(None)).count() == 0
    check.close(); fengine.dispose()


def test_ambiguous_post_commit_failure_retry_deposits_nothing_twice(db_path):
    """Checkpoint commit actually lands but reports failure: the retry
    reconciles the buffered row as durable, prunes it, and deposits
    nothing twice -- marker, deposit and result row stay singular."""
    engine, session = open_session(db_path)
    ensure_batch(session, 100, 199, batch_seq=1)
    session.commit(); session.close(); engine.dispose()
    service, factory, fengine = _real_service(db_path)
    service._note_evaluated_interval("BTCUSDT:Futures", 100, 199)
    calls = {"n": 0}

    def ambiguous_factory():
        sess = factory()
        real_commit = sess.commit

        def commit():
            calls["n"] += 1
            result = real_commit()  # the commit lands...
            if calls["n"] == 2:  # ...but the caller is told it failed
                raise RuntimeError("ambiguous commit outcome")
            return result
        sess.commit = commit
        return sess

    outcomes = service._flush_evaluation_checkpoints(ambiguous_factory)
    assert outcomes["BTCUSDT:Futures"].startswith("error:")
    check = factory()
    # The commit did land: marker, deposit and result row are durable.
    assert EvaluationCheckpointStore().resume_after(check, KEY) == 199
    assert check.query(EvaluationResult).count() == 1
    assert check.query(EvaluationIntervalDeposit).count() == 1
    check.close()
    # Buffer retained because success was never reported.
    assert len(service.__dict__["_evaluation_result_buffer"][
        "BTCUSDT:Futures"]) == 1
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes["BTCUSDT:Futures"] == "already_recorded"
    assert service.__dict__["_evaluation_result_buffer"][
        "BTCUSDT:Futures"] == []
    check = factory()
    assert check.query(EvaluationResult).count() == 1
    assert check.query(EvaluationIntervalDeposit).count() == 1
    assert EvaluationCheckpointStore().resume_after(check, KEY) == 199
    check.close(); fengine.dispose()


def test_process_crash_after_lifecycle_commit_replay_links_staged_rows(db_path):
    """Lifecycle commit lands its per-transition result rows, then the
    process dies before any checkpoint flush (buffer/frontier lost).
    Replay re-evaluates the interval in a fresh service: the durable
    rows are linked atomically with the marker, no transition is
    re-issued and no evaluated receipt duplicates them."""
    from capitalguard.application.services import alert_service as mod
    engine, session = open_session(db_path)
    ensure_batch(session, 100, 199, batch_seq=1)
    session.commit(); session.close(); engine.dispose()
    service, factory, fengine = _real_service(db_path)
    _stage_two_transitions(service, factory)
    # Crash: discard the service and every in-memory buffer/frontier.
    # Its lease stands until the TTL expires in the database clock;
    # only then may the restarted process acquire (no stealing from
    # a possibly-live owner).
    del service
    from sqlalchemy import text as _text
    _expire = factory()
    _expire.execute(_text(
        "UPDATE path_leases SET expires_at = "
        "datetime('now', '-1 second')"))
    _expire.commit(); _expire.close()
    mod._TICK_CONTEXT.set(None)
    restarted, factory2, fengine2 = _real_service(db_path)
    restarted._note_evaluated_interval("BTCUSDT:Futures", 100, 199)
    outcomes = restarted._flush_evaluation_checkpoints(factory2)
    assert outcomes["BTCUSDT:Futures"] == "advanced"
    check = factory2()
    assert EvaluationCheckpointStore().resume_after(check, KEY) == 199
    rows = check.query(EvaluationResult).order_by(
        EvaluationResult.event_id).all()
    assert [(r.event_id, r.action, r.checkpoint_batch_seq)
            for r in rows] == [(11, "ACTIVATED", 1), (12, "TP1_HIT", 1)]
    deposit = check.query(EvaluationIntervalDeposit).one()
    assert deposit.result_count == 2
    check.close(); fengine.dispose(); fengine2.dispose()


def test_lifecycle_commit_stages_one_row_per_event_in_its_transaction(db_path):
    """Lifecycle staging: two new financial events in one transaction
    (one already flushed before commit) stage two individual result
    rows in that same transaction; intent rows stage nothing."""
    from types import SimpleNamespace
    from capitalguard.application.services import alert_service as mod
    from capitalguard.application.services.lifecycle_service import (
        LifecycleService)
    from capitalguard.infrastructure.db.models.recommendation import (
        RecommendationEvent)
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"timeout": 30})
    Base.metadata.create_all(engine, tables=[RecommendationEvent.__table__])
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    service, _factory, _fengine = _real_service(db_path)
    service.__dict__["_evaluation_checkpoint_enabled"] = True
    service.__dict__["_evaluation_checkpoint_session_factory"] = factory
    lifecycle = LifecycleService.__new__(LifecycleService)
    lifecycle.alert_service = service
    mod._TICK_CONTEXT.set({"key": "BTCUSDT:Futures", "agg_start": 100,
                           "agg_end": 199, "transitions": []})
    # Worker ownership acquired before the lifecycle transaction
    # opens, as the symbol worker does before tick evaluation.
    service._ensure_checkpoint_generation("BTCUSDT:Futures", KEY, factory)
    session = factory()
    session.add(RecommendationEvent(
        recommendation_id=7, event_type="ACTIVATED",
        event_data={"price": "100"}))
    session.flush()  # flushed before commit: still captured
    session.add(RecommendationEvent(
        recommendation_id=7, event_type="TP1_HIT",
        event_data={"price": "101"}))
    session.add(RecommendationEvent(
        recommendation_id=7, event_type="PRIVATE_NOTICE_INTENT",
        event_data={}))
    obj = SimpleNamespace(id=7, asset="BTCUSDT", market="Futures",
                          status="ACTIVE")
    lifecycle._stage_tick_result_rows(session, obj)
    session.commit()
    rows = session.query(EvaluationResult).order_by(
        EvaluationResult.event_id).all()
    assert [(r.subject_id, r.action, r.result_status, r.generation)
            for r in rows] == [
        (7, "ACTIVATED", "ACTIVE", 1), (7, "TP1_HIT", "ACTIVE", 1)]
    assert len({r.transition_key for r in rows}) == 2
    session.close()
    service.stop()  # join the checkpoint thread acquisition started
    engine.dispose(); _fengine.dispose()


# ── Real tick transition, generation fenced in the result transaction ──

async def _real_tick_env(db_path, monkeypatch):
    """Full real path: router -> symbol worker -> lifecycle commit ->
    checkpoint flush, on an isolated full-schema SQLite database.
    Only Telegram delivery/rebuild scheduling are stubbed (deliveries
    stay PENDING rows); the transition, its result row and the marker
    are all written by production code."""
    import asyncio
    import types
    from decimal import Decimal
    from unittest.mock import MagicMock

    from sqlalchemy.orm import scoped_session

    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.services.lifecycle_service import (
        LifecycleService)
    from capitalguard.application.services.publication_outbox_service import (
        PublicationOutboxService)
    from capitalguard.application.strategy.engine import StrategyEngine
    from capitalguard.domain.entities import OrderType
    from capitalguard.infrastructure.db import models as _models  # noqa: F401
    from capitalguard.infrastructure.db import uow
    from capitalguard.infrastructure.db.models import (
        PublishedMessage, Recommendation, RecommendationStatusEnum)
    from capitalguard.infrastructure.db.repository import (
        RecommendationRepository, UserRepository)

    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"timeout": 30})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    scoped = scoped_session(factory, scopefunc=uow._session_scope_key)
    monkeypatch.setattr(uow, "SessionScoped", scoped)
    monkeypatch.setattr(uow, "_session_factory", factory)
    session = factory()
    user = UserRepository(session).find_or_create(
        telegram_id=7912, first_name="A")
    rec = Recommendation(
        analyst_id=user.id, asset="BTCUSDT", side="LONG",
        entry=Decimal("100"), stop_loss=Decimal("90"),
        targets=[{"price": "110", "close_percent": 100}],
        status=RecommendationStatusEnum.ACTIVE, market="Futures",
        order_type=OrderType.LIMIT)
    session.add(rec)
    session.commit()
    session.add(PublishedMessage(
        recommendation_id=rec.id, telegram_channel_id=-1009990002,
        telegram_message_id=20))
    ensure_batch(session, 100, 199, batch_seq=1)
    session.commit()
    rec_id = rec.id
    session.close()

    repo = RecommendationRepository()
    life = LifecycleService(
        repo=repo, notifier=MagicMock(),
        outbox_service=PublicationOutboxService(repo, MagicMock()))

    async def _no_cached_price(asset, market):
        return None

    svc = AlertService(
        life, types.SimpleNamespace(get_cached_price=_no_cached_price),
        repo, StrategyEngine(lifecycle_service=life))
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    life.alert_service = svc
    svc.schedule_rebuild_index = lambda: True
    svc._evaluation_checkpoint_session_factory = factory
    svc.price_queue = asyncio.Queue()
    assert await svc.build_triggers_index()
    router = asyncio.ensure_future(svc._route_ticks())
    return types.SimpleNamespace(
        engine=engine, factory=factory, scoped=scoped, svc=svc,
        life=life, rec_id=rec_id, router=router)


async def _feed_stop_tick(env):
    import asyncio
    await env.svc.price_queue.put({
        "symbol": "BTCUSDT", "market": "Futures", "low": "88",
        "high": "92", "close": "88.5", "agg_id": 199})
    await asyncio.wait_for(env.svc.price_queue.join(), 10)
    queue = env.svc._symbol_queues.get("BTCUSDT:Futures")
    if queue is not None:
        await asyncio.wait_for(queue.join(), 10)


async def _stop_tick_env(env):
    import asyncio
    tasks = [env.router] + list(env.svc._symbol_workers.values())
    for task in tasks:
        task.cancel()
    for task in tasks:
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    # The wired tick started the checkpoint thread, which renews/
    # flushes on its own sessions every renew interval: stop() joins
    # it (and releases the leases) before the engine is disposed, or
    # it keeps committing into later tests and races their teardown
    # close_all_sessions() with its commit().
    await asyncio.to_thread(env.svc.stop)
    env.scoped.remove()
    env.engine.dispose()


@pytest.mark.asyncio
async def test_real_tick_transition_generation_checked_in_result_transaction(
        db_path, monkeypatch):
    """End to end, no manual transition: a real stop tick closes the
    recommendation through the lifecycle, its one actual result row
    carries the worker generation verified inside that same commit,
    and the checkpoint flush links it atomically with deposit+marker."""
    from capitalguard.infrastructure.db.models import (
        Recommendation, RecommendationEvent, RecommendationStatusEnum)
    env = await _real_tick_env(db_path, monkeypatch)
    try:
        await _feed_stop_tick(env)
        env.svc._flush_evaluation_checkpoints(env.factory)
        check = env.factory()
        rec = check.get(Recommendation, env.rec_id)
        assert rec.status == RecommendationStatusEnum.CLOSED
        events = check.query(RecommendationEvent).filter_by(
            recommendation_id=env.rec_id).all()
        assert [e.event_type for e in events] == ["FINAL_CLOSE"]
        rows = check.query(EvaluationResult).all()
        assert [(r.subject_id, r.event_id, r.action, r.generation,
                 r.checkpoint_batch_seq) for r in rows] == [
            (env.rec_id, events[0].id, "FINAL_CLOSE", 1, 1)]
        store = EvaluationCheckpointStore()
        assert store.resume_after(check, KEY) == 199
        deposit = check.query(EvaluationIntervalDeposit).one()
        assert (deposit.result_count, deposit.generation) == (1, 1)
        check.close()
    finally:
        await _stop_tick_env(env)


@pytest.mark.asyncio
async def test_stale_worker_real_tick_transition_rejected_whole(
        db_path, monkeypatch):
    """Frozen worker wakes after ownership transfer: its real stop
    tick transition is rejected inside the result transaction, whole
    -- no status change, no financial event, no result row, no
    delivery, no marker -- and the rejection is named owner-visible
    with the worker and current generations."""
    from capitalguard.infrastructure.db.models import (
        PublicationDelivery, Recommendation, RecommendationEvent,
        RecommendationStatusEnum)
    env = await _real_tick_env(db_path, monkeypatch)
    try:
        from sqlalchemy import text as _text
        from capitalguard.application.services.worker_lease import (
            WorkerLeaseStore)
        store = EvaluationCheckpointStore()
        leases = WorkerLeaseStore()
        session = env.factory()
        grant = leases.acquire(
            session, KEY, env.svc._lease_owner_id())
        session.commit()
        worker_generation = grant.generation
        env.svc._worker_lease_grants["BTCUSDT:Futures"] = grant
        env.svc._evaluation_checkpoint_generations[
            "BTCUSDT:Futures"] = worker_generation
        # This worker freezes past its lease TTL (database clock);
        # ownership transfers to a live owner at a higher generation.
        session.execute(_text(
            "UPDATE path_leases SET expires_at = "
            "datetime('now', '-1 second')"))
        session.commit()
        current = leases.acquire(session, KEY, "worker-live-owner")
        session.commit()
        session.close()
        current_generation = current.generation
        assert current_generation == worker_generation + 1

        await _feed_stop_tick(env)

        check = env.factory()
        rec = check.get(Recommendation, env.rec_id)
        assert rec.status == RecommendationStatusEnum.ACTIVE
        assert check.query(RecommendationEvent).filter_by(
            recommendation_id=env.rec_id).count() == 0
        assert check.query(EvaluationResult).count() == 0
        assert check.query(PublicationDelivery).count() == 0
        assert check.query(EvaluationIntervalDeposit).count() == 0
        assert store.resume_after(check, KEY) is None
        outcome = env.svc._evaluation_checkpoint_outcomes[
            "BTCUSDT:Futures"]
        assert outcome == (
            f"stale_lease_rejected:worker={worker_generation}"
            f":current={current_generation}")
        assert "BTCUSDT:Futures" in \
            env.svc._evaluation_checkpoint_blocked
        # Fenced, not failed: no evaluation-failure record and no
        # catch-up/resync request for a path the live owner holds.
        assert "BTCUSDT:Futures" not in \
            env.svc.__dict__.get("_eval_failure_pending", {})
        assert "BTCUSDT" not in env.svc._degraded_symbols
        check.close()
    finally:
        await _stop_tick_env(env)


def test_shadow_disabled_writer_is_not_wired(db_path):
    """The phase-1 writer exists beside the live path even with its
    kill switch off (enabled is a bool property): checkpoint
    staging/advance must stay unwired then, or result rows stage
    while the shadow is off (the DML-count regression) -- but
    worker ownership/fencing is wired regardless of the shadow
    switch, or a second process steals a live symbol whenever
    EVENT_LOG_SHADOW_ENABLED is off (its default)."""
    from types import SimpleNamespace
    service, _factory, fengine = _real_service(db_path)
    service.__dict__["_evaluation_checkpoint_enabled"] = True
    service.__dict__["_evaluation_checkpoint_session_factory"] = None
    service.__dict__["streamer"] = SimpleNamespace(
        event_log_shadow=SimpleNamespace(enabled=False))
    assert service._evaluation_checkpoint_wired() is False
    # A hand-assigned streamer alone is not live wiring; start()'s
    # runner setting the live flag is (shadow switch irrelevant).
    assert service._worker_lease_wired() is False
    service.__dict__["_worker_lease_live_started"] = True
    assert service._worker_lease_wired() is True
    service.__dict__["streamer"] = SimpleNamespace(
        event_log_shadow=SimpleNamespace(enabled=True))
    assert service._evaluation_checkpoint_wired() is True
    assert service._worker_lease_wired() is True
    fengine.dispose()


def test_postgresql_shadow_disabled_fencing_without_checkpoint_writes(
        tmp_path, monkeypatch):
    """Real PostgreSQL, shadow kill switch off: even with a verified
    phase-1 batch present and an evaluated frontier, checkpointing
    writes NOTHING -- no deposit, no result row, marker unmoved,
    staging 0 -- while ownership/fencing runs independently: the
    tick write verifies under the lease+checkpoint row locks and
    a rival process cannot steal the symbol."""
    import asyncio
    from types import SimpleNamespace
    from capitalguard.application.services import alert_service as mod
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.infrastructure.db import uow
    pgserver = pytest.importorskip("pgserver")
    server = pgserver.get_server(str(tmp_path / "pgdata"))
    service = None
    try:
        engine = create_engine(server.get_uri())
        Base.metadata.create_all(engine, tables=TABLES)
        factory = sessionmaker(bind=engine, expire_on_commit=False)
        # Production wiring: no injected factory, the live default
        # factory is this database, streamer present, shadow off.
        monkeypatch.setattr(uow, "_session_factory", factory)
        session = factory()
        ensure_batch(session, 100, 199, batch_seq=1)
        session.commit(); session.close()
        service = AlertService.__new__(AlertService)
        service.__dict__.update({
            "_evaluated_state": {},
            "_evaluated_lock": threading.Lock(),
            "_evaluation_checkpoint_enabled": True,
            "_evaluation_checkpoint_session_factory": None,
            "_evaluation_checkpoint_generations": {},
            "_evaluation_checkpoint_outcomes": {},
            "_evaluation_checkpoint_blocked": set(),
            "_evaluation_checkpoint_result_writers": {},
            "_evaluation_result_buffer": {},
            "_stopping": False,
            # start()'s live runner built the streamer (production
            # wiring, shadow off); hand-assignment alone is not.
            "_worker_lease_live_started": True,
            "streamer": SimpleNamespace(
                event_log_shadow=SimpleNamespace(enabled=False)),
        })
        assert service._evaluation_checkpoint_wired() is False
        assert service._worker_lease_wired() is True
        service._note_evaluated_interval("BTCUSDT:Futures", 100, 199)
        assert service._flush_evaluation_checkpoints(factory) == {}
        mod._TICK_CONTEXT.set({"key": "BTCUSDT:Futures",
                               "agg_start": 100, "agg_end": 199,
                               "transitions": []})
        obj = SimpleNamespace(asset="BTCUSDT", market="Futures")
        session = factory()
        # Fenced shadow-off (acquires the lease, generation 1);
        # result staging stays shadow-gated at 0.
        assert service.verify_tick_generation(session, obj) == 1
        assert service.stage_tick_results(session, obj, [{
            "transition_key": "recommendation_event:11",
            "subject_type": "recommendation", "subject_id": 7,
            "event_id": 11, "action": "ACTIVATED",
            "result_status": "ACTIVE", "payload": {}}]) == 0
        session.commit()
        mod._TICK_CONTEXT.set(None)
        # No checkpoint advance/deposit/result; the checkpoint row
        # carries only the fencing generation, marker unmoved.
        assert EvaluationCheckpointStore().resume_after(
            session, KEY) is None
        assert session.query(EvaluationIntervalDeposit).count() == 0
        assert session.query(EvaluationResult).count() == 0
        leases = session.query(PathLease).all()
        assert [(row.owner_id, row.generation, row.state)
                for row in leases] == [
                    (service._lease_owner_id(), 1, "active")]
        session.close()
        # A rival process cannot steal BTC while the shadow is off.
        rival = AlertService.__new__(AlertService)
        rival.__dict__.update({
            "_evaluated_state": {},
            "_evaluated_lock": threading.Lock(),
            "_evaluation_checkpoint_enabled": True,
            "_evaluation_checkpoint_session_factory": None,
            "_evaluation_checkpoint_generations": {},
            "_evaluation_checkpoint_outcomes": {},
            "_evaluation_checkpoint_blocked": set(),
            "_evaluation_checkpoint_result_writers": {},
            "_evaluation_result_buffer": {},
            "_stopping": False,
            # start()'s live runner built the streamer (production
            # wiring, shadow off); hand-assignment alone is not.
            "_worker_lease_live_started": True,
            "streamer": SimpleNamespace(
                event_log_shadow=SimpleNamespace(enabled=False)),
        })
        assert asyncio.run(
            rival._ensure_tick_generation("BTCUSDT:Futures")) is False
        engine.dispose()
    finally:
        if service is not None:
            service.__dict__["_stopping"] = True
            wake = service.__dict__.get("_evaluation_checkpoint_wake")
            if wake is not None:
                wake.set()
        server.cleanup()


def test_stale_tick_context_from_other_service_keeps_buffer(db_path):
    """A tick context staged by another service instance (or leaked
    from an earlier tick) must not suppress this service's buffered
    evaluated row for the same bounds."""
    from capitalguard.application.services import alert_service as mod
    service, _factory, fengine = _real_service(db_path)
    mod._TICK_CONTEXT.set({
        "key": "BTCUSDT:Futures", "agg_start": 100, "agg_end": 199,
        "transitions": ["recommendation_event:11"],
        "checkpoint_service_id": id(object())})
    service._note_evaluated_interval("BTCUSDT:Futures", 100, 199)
    buffered = service.__dict__["_evaluation_result_buffer"][
        "BTCUSDT:Futures"]
    assert [(r["agg_start"], r["agg_end"]) for r in buffered] == [
        (100, 199)]
    fengine.dispose()


def test_flush_lease_held_symbol_isolated_other_symbol_advances(db_path):
    """Live lease wiring in the flush: BTC held by another live
    owner stops only BTC (named lease_held, marker unmoved, no
    generation stolen); ETH acquires its lease and advances in the
    same flush."""
    from capitalguard.application.services.worker_lease import (
        WorkerLeaseStore)
    eth_key = CheckpointKey("binance", "Futures", "ETHUSDT")
    engine, session = open_session(db_path)
    ensure_batch(session, 100, 199, batch_seq=1)
    ensure_batch(session, 100, 199, batch_seq=1, key=eth_key)
    WorkerLeaseStore().acquire(session, KEY, "worker-live-owner")
    session.commit(); session.close(); engine.dispose()
    service, factory, fengine = _real_service(db_path)
    service._note_evaluated_interval("BTCUSDT:Futures", 100, 199)
    service._note_evaluated_interval("ETHUSDT:Futures", 100, 199)
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes["BTCUSDT:Futures"].startswith(
        "lease_held:owner=worker-live-owner")
    assert outcomes["ETHUSDT:Futures"] == "advanced"
    check = factory()
    store = EvaluationCheckpointStore()
    assert store.resume_after(check, KEY) is None
    assert store.resume_after(check, eth_key) == 199
    # The held symbol's generation was not bumped by the attempt.
    assert store.get(check, KEY).generation == 1
    assert WorkerLeaseStore().get(check, eth_key).owner_id == \
        service._lease_owner_id()
    check.close(); fengine.dispose()
