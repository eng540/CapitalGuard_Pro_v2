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
    EvaluationCheckpoint, EvaluationEffect, EvaluationIntervalDeposit,
)
from capitalguard.infrastructure.db.models.event_log import (
    MarketEventBatchHead,
    MarketEventLog,
)

KEY = CheckpointKey("binance", "Futures", "BTCUSDT")
TABLES = [EvaluationCheckpoint.__table__,
          EvaluationIntervalDeposit.__table__,
          EvaluationEffect.__table__, MarketEventLog.__table__,
          MarketEventBatchHead.__table__]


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
    session.add(MarketEventBatchHead(
        venue=key.venue, market=key.market, symbol=key.symbol,
        batch_seq=batch_seq, id_min=start, id_max=end, event_count=1,
        fingerprint=batch_fingerprint(
            scope=key.scope, batch_seq=batch_seq, id_min=start, id_max=end,
            event_fingerprints=[event.fingerprint()], prev_fingerprint=""),
        prev_fingerprint=""))
    session.flush()
    return batch_seq


def _write_effect(session, start, end):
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
    assert heads == {"20261231_evaluation_checkpoints"}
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
        "_evaluation_checkpoint_effect_writers": {
            "BTCUSDT:Futures": lambda sess, start, end: (
                _write_effect(sess, start, end))},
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
            effect_writer=lambda sess: _write_effect(sess, 1, 10))
        assert result.outcome is AdvanceOutcome.ADVANCED
        session.rollback()
        assert store.resume_after(session, KEY) is None
        assert session.query(EvaluationIntervalDeposit).count() == 0
        # Commit: both survive together.
        result = store.advance_with_deposit(
            session, KEY, interval_start_agg_id=1,
            interval_end_agg_id=10, batch_seq=1,
            interval_fingerprint=fingerprint, generation=generation,
            effect_writer=lambda sess: _write_effect(sess, 1, 10))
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
            effect_writer=lambda sess: _write_effect(sess, 11, 20))
        assert stale.outcome is AdvanceOutcome.STALE_GENERATION
        session.rollback()
        session.close(); other.close(); engine.dispose()
    finally:
        server.cleanup()


def test_deposit_without_effect_writer_refused(db_path):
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
    assert result.outcome is AdvanceOutcome.EFFECT_WRITER_REQUIRED
    session.rollback()
    assert store.resume_after(session, KEY) is None
    assert session.query(EvaluationIntervalDeposit).count() == 0
    session.close(); engine.dispose()


def test_effect_and_marker_commit_or_roll_back_together(db_path):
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
                  effect_writer=lambda sess: _write_effect(sess, 1, 10))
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
    assert deposit.effect_count == 1
    assert deposit.effect_fingerprint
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
        "_evaluation_checkpoint_effect_writers": {
            "BTCUSDT:Futures": lambda sess, start, end: (
                _write_effect(sess, start, end))},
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
    """AlertService with NO injected effect writer: production default."""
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
        "_evaluation_checkpoint_effect_writers": {},
        "_evaluation_effect_buffer": {},
        "_stopping": False,
    })
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"timeout": 30})
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    return service, factory, engine


def test_production_effect_writer_moves_checkpoint_in_periodic_flush(db_path):
    """No injection: actual evaluated disposition -> effect row +
    deposit + marker in the periodic flush transaction."""
    from capitalguard.application.services import alert_service as mod
    engine, session = open_session(db_path)
    ensure_batch(session, 100, 199, batch_seq=1)
    session.commit(); session.close(); engine.dispose()
    service, factory, fengine = _real_service(db_path)
    # Actual AlertService effect path: lifecycle commit noted during
    # the tick, then the evaluated interval completes.
    mod._TICK_COMMITS.set(set())
    service.note_committed_mutation("BTCUSDT", "Futures")
    service._note_evaluated_interval("BTCUSDT:Futures", 100, 199)
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes["BTCUSDT:Futures"] == "advanced"
    check = factory()
    assert EvaluationCheckpointStore().resume_after(check, KEY) == 199
    effects = check.query(EvaluationEffect).all()
    assert [(e.agg_start, e.agg_end, e.kind) for e in effects] == [
        (100, 199, "lifecycle_commit")]
    deposit = check.query(EvaluationIntervalDeposit).one()
    assert deposit.effect_count == 1
    assert deposit.effect_fingerprint
    # Buffer drained only after commit; second flush duplicates nothing.
    assert service.__dict__["_evaluation_effect_buffer"][
        "BTCUSDT:Futures"] == []
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes["BTCUSDT:Futures"] == "already_recorded"
    assert check.query(EvaluationEffect).count() == 1
    check.close(); fengine.dispose()


def test_real_effect_atomicity_failed_commit_retains_buffer(db_path):
    """Commit failure: no effect, no deposit, no marker; buffer kept
    and the retry deposits exactly once."""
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
    assert check.query(EvaluationEffect).count() == 0
    assert check.query(EvaluationIntervalDeposit).count() == 0
    check.close()
    assert service.__dict__["_evaluation_effect_buffer"][
        "BTCUSDT:Futures"] == [(100, 199, "evaluated")]
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes["BTCUSDT:Futures"] == "advanced"
    check = factory()
    assert EvaluationCheckpointStore().resume_after(check, KEY) == 199
    assert check.query(EvaluationEffect).count() == 1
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
    check.close()
    # Partial fill of the first gap confirms through the second island.
    service._note_evaluated_interval(key, 200, 299)
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes[key] == "advanced"
    check = factory()
    assert EvaluationCheckpointStore().resume_after(check, KEY) == 399
    assert check.query(EvaluationEffect).count() == 3
    check.close()
    # Second gap still open: no advance past it.
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes[key] == "already_recorded"
    service._note_evaluated_interval(key, 400, 499)
    outcomes = service._flush_evaluation_checkpoints(factory)
    assert outcomes[key] == "advanced"
    check = factory()
    assert EvaluationCheckpointStore().resume_after(check, KEY) == 599
    assert check.query(EvaluationEffect).count() == 5
    check.close(); fengine.dispose()
