"""count_mismatch snapshot bound (live 2027-01-02 ARBUSDT/BNBUSDT).

verify_chain_context opened the event-row stream before paging
heads, with no shared snapshot and the event-log writer unfenced
by the boot lease: a batch committed by a live writer during
verification appeared in a later heads page with no rows in the
earlier stream and was named a false, fatal count_mismatch.
Verification is now bounded to the tail captured first; a real
mismatch at/below that tail stays fatal named.
"""
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services import progress_checkpoints
from capitalguard.application.services.evaluation_checkpoint import (
    CheckpointKey)
from capitalguard.application.services.event_log_shadow import (
    upsert_tail_anchor)
from capitalguard.application.services.progress_checkpoints import (
    ProgressCheckpointStore)
from capitalguard.domain.market_event import MarketEvent, batch_fingerprint
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
    EvaluationCheckpoint, EvaluationIntervalDeposit, EvaluationResult)
from capitalguard.infrastructure.db.models.event_log import (
    MarketEventBatchHead, MarketEventLog, MarketEventLogAnchor)
from capitalguard.infrastructure.db.models.path_lease import PathLease
from capitalguard.infrastructure.db.models.progress_checkpoint import (
    EvidenceManifest, MarketEventReceipt, PathProgressCheckpoint)

BTC = CheckpointKey("binance", "Futures", "BTCUSDT")
TABLES = [EvaluationCheckpoint.__table__,
          EvaluationIntervalDeposit.__table__,
          EvaluationResult.__table__, MarketEventLog.__table__,
          MarketEventBatchHead.__table__,
          MarketEventLogAnchor.__table__,
          PathProgressCheckpoint.__table__,
          MarketEventReceipt.__table__, EvidenceManifest.__table__,
          PathLease.__table__]


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "boot.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine, tables=TABLES)
    engine.dispose()
    return path


def factory_for(db_path):
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"timeout": 30})
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


def ensure_batch(session, key, start, end, batch_seq):
    event = MarketEvent(
        venue=key.venue, market=key.market, symbol=key.symbol,
        agg_id=end, price="100", qty="1", event_time_ms=1000,
        receive_time_ms=1000, source="live", sequence_state="window",
        window_n=end - start + 1, low="99", high="101",
        event_time_end_ms=1000, legs_json=None)
    session.add(MarketEventLog(
        venue=key.venue, market=key.market, symbol=key.symbol,
        agg_id=end, price="100", qty="1", event_time_ms=1000,
        receive_time_ms=1000, sources="live", sequence_state="window",
        window_n=end - start + 1, low="99", high="101",
        event_time_end_ms=1000, legs_json=None,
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
        scope=key.scope, batch_seq=batch_seq, id_min=start, id_max=end,
        event_fingerprints=[event.fingerprint()],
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


def seed(db_path, batches):
    engine, factory = factory_for(db_path)
    session = factory()
    for key, start, end, seq in batches:
        ensure_batch(session, key, start, end, seq)
    session.commit()
    session.close()
    engine.dispose()


def test_batch_committed_during_verification_is_outside_bound(
        db_path, monkeypatch):
    seed(db_path, [(BTC, 1, 10, 1), (BTC, 11, 20, 2)])
    engine, factory = factory_for(db_path)
    with engine.connect() as conn:
        conn.execute(text("PRAGMA journal_mode=WAL"))
    inserted = []

    def writer_commits_mid_verify(counter):
        if inserted:
            return
        inserted.append(True)
        other_engine, other_factory = factory_for(db_path)
        session = other_factory()
        try:
            ensure_batch(session, BTC, 21, 30, 3)
            session.commit()
        finally:
            session.close()
            other_engine.dispose()

    monkeypatch.setattr(progress_checkpoints, "_cooperative_yield",
                        writer_commits_mid_verify)
    session = factory()
    try:
        context = ProgressCheckpointStore().verify_chain_context(
            session, BTC, page_size=1)
    finally:
        session.close()
        engine.dispose()
    assert inserted, "writer hook never ran during verification"
    assert context.problems == ()
    assert context.through_batch_seq == 2
    assert context.verified_event_total == 2


def test_real_count_mismatch_below_tail_stays_named(db_path):
    seed(db_path, [(BTC, 1, 10, 1), (BTC, 11, 20, 2)])
    engine, factory = factory_for(db_path)
    session = factory()
    try:
        head = session.query(MarketEventBatchHead).filter_by(
            venue=BTC.venue, market=BTC.market, symbol=BTC.symbol,
            batch_seq=1).one()
        head.event_count = 2  # one row stored, head claims two
        session.commit()
        context = ProgressCheckpointStore().verify_chain_context(
            session, BTC)
    finally:
        session.close()
        engine.dispose()
    assert "count_mismatch:1" in context.problems
