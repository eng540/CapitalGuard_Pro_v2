"""Architecture phase 2 acceptance: durable checkpoints, restart resume.

Covers blueprint 6.5 continuity outcomes that belong to the marker:
crash between evaluation and marker commit replays idempotently, three
restarts during one catch-up lose and duplicate nothing, a gap never
moves the marker, a conflicting fingerprint is rejected, and a stale
owner generation is fenced out after an ownership transfer.
"""
import hashlib

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.evaluation_checkpoint import (
    AdvanceOutcome,
    CheckpointKey,
    EvaluationCheckpointStore,
)
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
    EvaluationCheckpoint,
)

KEY = CheckpointKey("binance", "futures", "BTCUSDT")
FP = lambda start, end: hashlib.sha256(f"{start}:{end}".encode()).hexdigest()


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "checkpoints.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine, tables=[EvaluationCheckpoint.__table__])
    engine.dispose()
    return path


def open_session(db_path):
    engine = create_engine(f"sqlite:///{db_path}")
    return engine, sessionmaker(bind=engine)()


def advance(store, session, start, end, generation=1, fingerprint=None):
    return store.advance(
        session, KEY,
        interval_start_agg_id=start, interval_end_agg_id=end,
        batch_seq=end // 1000,
        interval_fingerprint=fingerprint or FP(start, end),
        generation=generation,
    )


def test_restart_resumes_after_last_evaluated(db_path):
    store = EvaluationCheckpointStore()
    engine, session = open_session(db_path)
    assert store.resume_after(session, KEY) is None
    assert advance(store, session, 100, 199).outcome is AdvanceOutcome.ADVANCED
    session.commit(); session.close(); engine.dispose()
    # Restart: a fresh engine/session resumes exactly after 199.
    engine, session = open_session(db_path)
    assert store.resume_after(session, KEY) == 199
    assert advance(store, session, 200, 299).outcome is AdvanceOutcome.ADVANCED
    session.commit(); session.close(); engine.dispose()


def test_three_restarts_during_catchup_no_loss_no_duplicate(db_path):
    store = EvaluationCheckpointStore()
    start = 1000
    for _ in range(3):
        engine, session = open_session(db_path)
        resume = store.resume_after(session, KEY)
        nxt = start if resume is None else resume + 1
        assert advance(store, session, nxt, nxt + 99).outcome is AdvanceOutcome.ADVANCED
        session.commit(); session.close(); engine.dispose()
    engine, session = open_session(db_path)
    assert store.resume_after(session, KEY) == 1299
    session.close(); engine.dispose()


def test_crash_before_commit_replays_idempotently(db_path):
    store = EvaluationCheckpointStore()
    engine, session = open_session(db_path)
    advance(store, session, 100, 199)
    session.rollback(); session.close(); engine.dispose()  # crash: nothing durable
    engine, session = open_session(db_path)
    assert store.resume_after(session, KEY) is None
    assert advance(store, session, 100, 199).outcome is AdvanceOutcome.ADVANCED
    session.commit()
    # Same interval again after commit: already recorded, marker unmoved.
    again = advance(store, session, 100, 199)
    assert again.outcome is AdvanceOutcome.ALREADY_RECORDED
    assert again.last_evaluated_agg_id == 199
    session.close(); engine.dispose()


def test_gap_never_moves_marker(db_path):
    store = EvaluationCheckpointStore()
    engine, session = open_session(db_path)
    advance(store, session, 100, 199); session.commit()
    result = advance(store, session, 300, 399)
    assert result.outcome is AdvanceOutcome.GAP
    assert result.last_evaluated_agg_id == 199
    session.rollback(); session.close(); engine.dispose()


def test_conflicting_fingerprint_rejected(db_path):
    store = EvaluationCheckpointStore()
    engine, session = open_session(db_path)
    advance(store, session, 100, 199); session.commit()
    result = advance(store, session, 100, 199, fingerprint=FP(0, 0))
    assert result.outcome is AdvanceOutcome.CONFLICT
    assert store.resume_after(session, KEY) == 199
    session.rollback(); session.close(); engine.dispose()


def test_stale_generation_fenced_after_transfer(db_path):
    store = EvaluationCheckpointStore()
    engine, session = open_session(db_path)
    gen1 = store.acquire(session, KEY); session.commit()
    advance(store, session, 100, 199, generation=gen1); session.commit()
    gen2 = store.acquire(session, KEY); session.commit()
    assert gen2 == gen1 + 1
    # Frozen old owner wakes and tries to advance: rejected whole.
    stale = advance(store, session, 200, 299, generation=gen1)
    assert stale.outcome is AdvanceOutcome.STALE_GENERATION
    assert store.resume_after(session, KEY) == 199
    session.rollback()
    # Current owner advances normally.
    assert advance(store, session, 200, 299, generation=gen2).outcome is AdvanceOutcome.ADVANCED
    session.commit(); session.close(); engine.dispose()


def test_paths_are_isolated(db_path):
    store = EvaluationCheckpointStore()
    engine, session = open_session(db_path)
    advance(store, session, 100, 199); session.commit()
    other = CheckpointKey("binance", "futures", "ETHUSDT")
    assert store.resume_after(session, other) is None
    assert store.resume_after(session, CheckpointKey("BINANCE", "Futures", "btcusdt")) == 199
    session.close(); engine.dispose()
