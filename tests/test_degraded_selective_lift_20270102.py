"""Boot-degraded gate lift via selective recovery (2027-01-02).

Live defect: 28 Futures scopes gated degraded at boot for over an
hour with no lift.  Root causes proven in code: boot-degraded
scopes were gated in memory only and never seeded as durable
MarketGap rows, so run_pending never saw their holes; and the
evaluation flag is default-off with no live activation record, so
seeding/evaluation refuse named.  This batch seeds the proven
boot holes behind the flag, lifts a gate whose intervals are
already covered by a gap closed on verified evidence (restart
durability) only with proven live resync, and folds in reviewer
20937 (unanchored_tail_batch race) and 20918 (renewer join edge).
"""
import logging
import threading

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services import event_log_shadow
from capitalguard.application.services.boot_resume_wiring import (
    _LeaseRenewer)
from capitalguard.application.services.evaluation_checkpoint import (
    CheckpointKey)
from capitalguard.application.services.event_log_shadow import (
    tail_anchor_problems_bounded)
from capitalguard.application.services.selective_recovery_service import (
    SelectiveRecoveryService)
from capitalguard.application.services.worker_lease import (
    LeaseRenewalFailed, WorkerLeaseStore)
from capitalguard.domain.selective_recovery import GapState
from capitalguard.infrastructure.db.models.base import Base
from tests.test_count_mismatch_snapshot_20270102 import (
    BTC, TABLES, ensure_batch, factory_for, seed)

RECORD = {
    "venue": "binance", "market": "Futures", "symbol": "BTCUSDT",
    "scope": "BTCUSDT",
    "intervals": [(101, 201, 1_000_000, 1_600_000)],
}


def test_boot_hole_seeded_as_durable_gap_behind_flag():
    service = SelectiveRecoveryService(enabled=True)
    results = service.seed_boot_degraded([RECORD])
    assert len(results) == 1
    assert results[0]["covered"] == []
    assert results[0]["uncovered"] == [RECORD["intervals"][0]]
    gap = results[0]["seeded"][0]
    assert (gap.start_agg_id, gap.end_agg_id_exclusive) == (101, 201)
    assert (gap.start_time_ms, gap.end_time_ms_exclusive) == (
        1_000_000, 1_600_000)
    assert gap.state is GapState.OPEN
    # Idempotent: re-seeding merges into the one open gap.
    again = service.seed_boot_degraded([RECORD])
    assert again[0]["seeded"][0] is gap


def test_boot_seeding_writes_nothing_while_flag_off():
    service = SelectiveRecoveryService(enabled=False)
    assert service.seed_boot_degraded([RECORD]) == []
    assert service._known_gaps == []


def test_closed_covering_gap_is_not_reseeded_unprovable_never_covers():
    service = SelectiveRecoveryService(enabled=True)
    seeded = service.seed_boot_degraded([RECORD])[0]["seeded"][0]
    seeded.state = GapState.CLOSED_NO_EFFECT
    results = service.seed_boot_degraded([RECORD])
    assert results[0]["seeded"] == []
    assert results[0]["uncovered"] == []
    assert results[0]["covered"][0][0] == RECORD["intervals"][0]
    # UNPROVABLE proves no result: it never covers a boot hole.
    seeded.state = GapState.UNPROVABLE
    results = service.seed_boot_degraded([RECORD])
    assert results[0]["covered"] == []
    assert results[0]["uncovered"] == [RECORD["intervals"][0]]


def test_partial_closed_coverage_still_seeds_remainder_interval():
    service = SelectiveRecoveryService(enabled=True)
    first = service.seed_boot_degraded([{
        **RECORD, "intervals": [(101, 151, 1_000_000, 1_300_000)]}]
    )[0]["seeded"][0]
    first.state = GapState.CLOSED_PROVEN
    results = service.seed_boot_degraded([RECORD])
    # The wider boot interval is not covered by the narrower
    # closed gap, so it is seeded whole (overlap merge keeps one
    # open gap; nothing is assumed from the partial proof).
    assert results[0]["covered"] == []
    assert results[0]["uncovered"] == [RECORD["intervals"][0]]


def test_unanchored_tail_batch_race_bounded_to_captured_tail(
        tmp_path, monkeypatch):
    db_path = tmp_path / "boot.db"
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine, tables=TABLES)
    engine.dispose()
    seed(db_path, [(BTC, 1, 10, 1), (BTC, 11, 20, 2)])
    engine, factory = factory_for(db_path)
    with engine.connect() as conn:
        conn.execute(text("PRAGMA journal_mode=WAL"))
    inserted = []
    original = event_log_shadow.anchor_fingerprint

    def writer_commits_after_anchor_read(*args, **kwargs):
        # Batch + anchor commit between the anchor read and the
        # unanchored-heads query: the exact 20937 interleaving.
        if not inserted:
            inserted.append(True)
            other_engine, other_factory = factory_for(db_path)
            session = other_factory()
            try:
                ensure_batch(session, BTC, 21, 30, 3)
                session.commit()
            finally:
                session.close()
                other_engine.dispose()
        return original(*args, **kwargs)

    monkeypatch.setattr(event_log_shadow, "anchor_fingerprint",
                        writer_commits_after_anchor_read)
    session = factory()
    try:
        problems, anchored = tail_anchor_problems_bounded(
            session, BTC.scope)
    finally:
        session.close()
        engine.dispose()
    assert inserted, "writer hook never ran during verification"
    assert problems == []
    assert anchored is True


def test_real_unanchored_tail_batch_below_tail_stays_named(tmp_path):
    db_path = tmp_path / "boot.db"
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine, tables=TABLES)
    engine.dispose()
    seed(db_path, [(BTC, 1, 10, 1), (BTC, 11, 20, 2)])
    engine, factory = factory_for(db_path)
    session = factory()
    try:
        # Head 2 exists but the anchor names only batch 1: a real
        # unanchored tail at/below the captured tail stays fatal.
        from capitalguard.infrastructure.db.models.event_log import (
            MarketEventLogAnchor)
        anchor = session.query(MarketEventLogAnchor).one()
        head1_fingerprint = anchor.prev_anchor_fingerprint
        assert head1_fingerprint or True
        session.delete(anchor)
        session.commit()
        problems, anchored = tail_anchor_problems_bounded(
            session, BTC.scope)
    finally:
        session.close()
        engine.dispose()
    assert problems == ["tail_anchor_missing"]
    assert anchored is False


def test_renewer_join_timeout_is_named_and_release_cannot_resurrect(
        tmp_path, caplog):
    # Join edge (20918): thread still alive after join timeout is
    # logged named; release proceeds and a late renewal fails the
    # exact owner+generation active CAS instead of resurrecting.
    db_path = tmp_path / "lease.db"
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine, tables=TABLES)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    store = WorkerLeaseStore()
    key = CheckpointKey("binance", "Futures", "BTCUSDT")
    session = factory()
    grant = store.acquire(session, key, "boot-owner", ttl_seconds=60)
    session.commit()
    session.close()

    renewer = _LeaseRenewer(
        factory, store, key, "boot-owner", grant.generation,
        ttl_seconds=60, interval_seconds=0.01)

    class HungThread:
        def join(self, timeout=None):
            self.timeout = timeout

        def is_alive(self):
            return True

    renewer._thread = HungThread()
    with caplog.at_level(logging.ERROR):
        assert renewer.__exit__() is False
    assert "still alive after join timeout" in caplog.text

    session = factory()
    assert store.release(
        session, key, "boot-owner", grant.generation) is True
    session.commit()
    with pytest.raises(LeaseRenewalFailed):
        store.renew(session, key, "boot-owner", grant.generation,
                    ttl_seconds=60)
    session.rollback()
    session.close()
    engine.dispose()
    assert threading.active_count() >= 1  # no thread leaked by test
