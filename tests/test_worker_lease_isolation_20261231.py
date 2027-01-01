"""Architecture audit 4.5/8.8 acceptance: lease/fencing ownership.

Covers: CAS acquisition only when absent/expired/evacuated (a live
owner cannot be stolen from, and a losing racer bumps no generation),
acquisition race with exactly one winner, generation rising only on
ownership change and taken from the existing checkpoint token (no
parallel system), renewal CAS (foreign owner/generation refused,
expiry from the database clock), a paused old owner writing after
transfer rejected whole with no result row, skewed worker clock with
no effect (no client time is an input anywhere), virtual shards +
hot-symbol dedicated shard + assignment epoch, and rebalance
evacuation at an agg_id bound during an open gap.
"""
import inspect
import threading
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.evaluation_checkpoint import (
    CheckpointKey, EvaluationCheckpointStore, StaleGenerationError,
    stage_result_rows)
from capitalguard.application.services.worker_lease import (
    DEFAULT_VIRTUAL_SHARDS, EvacuationNotReady, LeaseHeldError,
    LeaseRenewalFailed, StaleAssignmentEpoch, StaleLeaseError,
    WorkerLeaseStore, moved_shards, scope_string, shard_key_for)
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
    EvaluationCheckpoint, EvaluationResult)
from capitalguard.infrastructure.db.models.path_lease import (
    PathLease, ShardAssignment)

KEY = CheckpointKey("binance", "Futures", "BTCUSDT")
TABLES = [PathLease.__table__, ShardAssignment.__table__,
          EvaluationCheckpoint.__table__, EvaluationResult.__table__]
STORE = WorkerLeaseStore()


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "leases.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine, tables=TABLES)
    engine.dispose()
    return path


def open_session(db_path):
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"timeout": 30})
    return engine, sessionmaker(bind=engine, expire_on_commit=False)()


def expire_lease(db_path):
    """Move expiry into the past in the database itself: the only
    clock that governs.  No worker-side time is involved."""
    engine, session = open_session(db_path)
    session.execute(text(
        "UPDATE path_leases SET expires_at = datetime('now', '-1 second')"))
    session.commit()
    session.close()
    engine.dispose()


def test_acquire_absent_then_live_owner_cannot_be_stolen(db_path):
    engine, s = open_session(db_path)
    grant = STORE.acquire(s, KEY, "worker-a", assignment_epoch=1)
    s.commit()
    assert grant.generation == 1
    # The lease generation IS the checkpoint generation: one token.
    assert EvaluationCheckpointStore().get(s, KEY).generation == 1
    assert STORE.get(s, KEY).owner_id == "worker-a"
    # A second process starting must not steal from the live owner,
    # and its failed CAS must not bump the generation.
    with pytest.raises(LeaseHeldError):
        STORE.acquire(s, KEY, "worker-b", assignment_epoch=1)
    s.rollback()
    # Same owner re-acquiring while active is likewise refused:
    # generation rises on ownership change, never on re-entry.
    with pytest.raises(LeaseHeldError):
        STORE.acquire(s, KEY, "worker-a", assignment_epoch=1)
    s.rollback()
    assert EvaluationCheckpointStore().get(s, KEY).generation == 1
    s.close()
    engine.dispose()


def test_acquisition_race_exactly_one_winner(db_path):
    barrier = threading.Barrier(2)
    outcomes = {}

    def racer(name):
        engine, s = open_session(db_path)
        barrier.wait(timeout=10)
        try:
            grant = STORE.acquire(s, KEY, name, assignment_epoch=1)
            s.commit()
            outcomes[name] = ("won", grant.generation)
        except LeaseHeldError:
            s.rollback()
            outcomes[name] = ("held", None)
        finally:
            s.close()
            engine.dispose()

    threads = [threading.Thread(target=racer, args=(n,))
               for n in ("worker-a", "worker-b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(v[0] for v in outcomes.values()) == ["held", "won"]
    engine, s = open_session(db_path)
    # Exactly one generation was minted; the loser bumped nothing.
    assert EvaluationCheckpointStore().get(s, KEY).generation == 1
    assert STORE.get(s, KEY).generation == 1
    s.close()
    engine.dispose()


def test_expired_lease_transfers_with_higher_generation(db_path):
    engine, s = open_session(db_path)
    first = STORE.acquire(s, KEY, "worker-a", assignment_epoch=1)
    s.commit()
    expire_lease(db_path)
    s.expire_all()
    second = STORE.acquire(s, KEY, "worker-b", assignment_epoch=2)
    s.commit()
    assert second.generation == first.generation + 1
    row = STORE.get(s, KEY)
    assert (row.owner_id, row.generation, row.assignment_epoch) == \
        ("worker-b", second.generation, 2)
    s.close()
    engine.dispose()


def test_paused_old_owner_write_rejected_whole(db_path):
    engine, s = open_session(db_path)
    old = STORE.acquire(s, KEY, "worker-a", assignment_epoch=1)
    s.commit()
    expire_lease(db_path)
    s.expire_all()
    new = STORE.acquire(s, KEY, "worker-b", assignment_epoch=1)
    s.commit()
    assert new.generation > old.generation
    # The old owner wakes and tries to write a result under its
    # stale generation: fencing inside the write transaction
    # rejects it whole, before any result row is staged.
    with pytest.raises(StaleLeaseError):
        STORE.verify_fencing(s, KEY, "worker-a", old.generation)
    s.rollback()
    with pytest.raises(StaleGenerationError):
        stage_result_rows(
            s, KEY, agg_start=1, agg_end=1, generation=old.generation,
            transitions=[dict(
                transition_key="recommendation_event:1",
                subject_type="recommendation", subject_id=1, event_id=1,
                action="closed", result_status="stop", payload={})])
    s.rollback()
    assert s.query(EvaluationResult).count() == 0
    # The current owner fences cleanly at its generation.
    assert STORE.verify_fencing(s, KEY, "worker-b", new.generation) \
        == new.generation
    s.rollback()
    s.close()
    engine.dispose()


def test_renewal_cas_foreign_owner_and_generation_refused(db_path):
    engine, s = open_session(db_path)
    grant = STORE.acquire(s, KEY, "worker-a", ttl_seconds=15,
                          assignment_epoch=1)
    s.commit()
    before = STORE.get(s, KEY).expires_at
    STORE.renew(s, KEY, "worker-a", grant.generation, ttl_seconds=15)
    s.commit()
    # Renewal never raises the generation.
    assert STORE.get(s, KEY).generation == grant.generation
    assert STORE.get(s, KEY).expires_at >= before
    with pytest.raises(LeaseRenewalFailed):
        STORE.renew(s, KEY, "worker-b", grant.generation)
    s.rollback()
    with pytest.raises(LeaseRenewalFailed):
        STORE.renew(s, KEY, "worker-a", grant.generation + 1)
    s.rollback()
    # Renewal after database-clock expiry fails even for the owner:
    # it must stop accepting new work, not resurrect its lease.
    expire_lease(db_path)
    s.expire_all()
    with pytest.raises(LeaseRenewalFailed):
        STORE.renew(s, KEY, "worker-a", grant.generation)
    s.rollback()
    s.close()
    engine.dispose()


def test_skewed_worker_clock_has_no_effect(db_path):
    # No client time is an input to acquisition, renewal, fencing or
    # evacuation: expiry is written and judged by the database clock
    # alone, so a worker clock skewed by hours changes nothing.
    for method in (STORE.acquire, STORE.renew, STORE.verify_fencing,
                   STORE.begin_evacuation, STORE.complete_evacuation):
        params = set(inspect.signature(method).parameters)
        assert not params & {"now", "clock", "current_time", "expires_at"}
    engine, s = open_session(db_path)
    grant = STORE.acquire(s, KEY, "worker-a", ttl_seconds=15,
                          assignment_epoch=1)
    s.commit()
    # A rival whose clock runs an hour fast still cannot acquire:
    # the database clock says the lease is live.
    with pytest.raises(LeaseHeldError):
        STORE.acquire(s, KEY, "worker-b-fast-clock", assignment_epoch=1)
    s.rollback()
    # And once the database clock passes expiry, the old owner --
    # however slow its clock -- is fenced and cannot renew.
    expire_lease(db_path)
    s.expire_all()
    with pytest.raises(StaleLeaseError):
        STORE.verify_fencing(s, KEY, "worker-a", grant.generation)
    s.rollback()
    s.close()
    engine.dispose()


def test_virtual_shards_hot_symbol_and_assignment_epoch(db_path):
    hot = {scope_string(KEY)}
    assert shard_key_for(KEY, hot_scopes=hot) == \
        "hot:binance:Futures:BTCUSDT"
    plain = shard_key_for(CheckpointKey("binance", "Futures", "ETHUSDT"))
    assert plain.startswith("shard:")
    assert 0 <= int(plain.split(":")[1]) < DEFAULT_VIRTUAL_SHARDS
    # Stable across calls/processes (sha256, never hash()).
    assert plain == shard_key_for(
        CheckpointKey("binance", "Futures", "ETHUSDT"))

    engine, s = open_session(db_path)
    first = STORE.assign_shards(
        s, ["worker-b", "worker-a"], epoch=1, hot_scopes=hot)
    s.commit()
    assert len(first) == DEFAULT_VIRTUAL_SHARDS + 1
    assert STORE.assigned_worker(s, KEY, hot_scopes=hot) == \
        first["hot:binance:Futures:BTCUSDT"]
    # A stale coordinator epoch is refused whole.
    with pytest.raises(StaleAssignmentEpoch):
        STORE.assign_shards(s, ["worker-c"], epoch=1, hot_scopes=hot)
    s.rollback()
    second = STORE.assign_shards(
        s, ["worker-a", "worker-b", "worker-c"], epoch=2, hot_scopes=hot)
    s.commit()
    assert moved_shards(first, second)  # rebalance has real moves
    assert STORE.assignment_map(s) == second
    # Removing the hot scope at a newer epoch drops its dedicated
    # shard row: the audited map must never name a worker the
    # current epoch did not assign.
    third = STORE.assign_shards(s, ["worker-a"], epoch=3)
    s.commit()
    assert STORE.assignment_map(s) == third
    assert STORE.assigned_worker(s, KEY, hot_scopes=hot) is None
    # The removed hot shard is reported as moved, so its old owner
    # is driven to evacuate it instead of silently keeping it.
    assert "hot:binance:Futures:BTCUSDT" in moved_shards(second, third)
    s.close()
    engine.dispose()


def test_moved_shards_reports_removed_shards():
    old = {"shard:000": "worker-a", "shard:001": "worker-b",
           "hot:binance:Futures:BTCUSDT": "worker-a"}
    # shard:000 unchanged, shard:001 reassigned, the hot shard
    # removed entirely, shard:002 newly added.
    new = {"shard:000": "worker-a", "shard:001": "worker-c",
           "shard:002": "worker-b"}
    assert moved_shards(old, new) == [
        "hot:binance:Futures:BTCUSDT", "shard:001", "shard:002"]
    # Removal alone is a move; identity is not.
    assert moved_shards(old, {}) == sorted(old)
    assert moved_shards(old, dict(old)) == []


def test_rebalance_evacuation_at_bound_during_gap(db_path):
    engine, s = open_session(db_path)
    old = STORE.acquire(s, KEY, "worker-a", assignment_epoch=1)
    s.commit()
    # Rebalance: old owner drains to agg 100 and stops receiving
    # past it; while evacuating nobody else can acquire.
    STORE.begin_evacuation(s, KEY, "worker-a", old.generation,
                           drain_until_agg_id=100)
    s.commit()
    with pytest.raises(LeaseHeldError):
        STORE.acquire(s, KEY, "worker-b", assignment_epoch=2)
    s.rollback()
    # The marker is short of the bound (gap still open): evacuation
    # is refused by name rather than skipping ids.
    with pytest.raises(EvacuationNotReady):
        STORE.complete_evacuation(s, KEY, "worker-a", old.generation)
    s.rollback()
    # Checkpoint commits up to the bound; evacuation now succeeds
    # and the new owner acquires with a higher generation, resuming
    # strictly after the bound -- no double effect, no skip.
    checkpoint = EvaluationCheckpointStore().get(s, KEY)
    checkpoint.last_evaluated_agg_id = 100
    s.commit()
    STORE.complete_evacuation(s, KEY, "worker-a", old.generation)
    s.commit()
    new = STORE.acquire(s, KEY, "worker-b", assignment_epoch=2)
    s.commit()
    assert new.generation == old.generation + 1
    assert EvaluationCheckpointStore().resume_after(s, KEY) == 100
    with pytest.raises(StaleLeaseError):
        STORE.verify_fencing(s, KEY, "worker-a", old.generation)
    s.rollback()
    s.close()
    engine.dispose()


def test_model_registered_and_single_alembic_head():
    from capitalguard.infrastructure.db import models
    assert models.PathLease is PathLease
    assert models.ShardAssignment is ShardAssignment
    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    revisions, downs = {}, set()
    for path in versions.glob("*.py"):
        namespace = {}
        exec(compile(path.read_text(), str(path), "exec"), namespace)
        if "revision" in namespace:
            revisions[namespace["revision"]] = path.name
            if namespace.get("down_revision"):
                downs.add(namespace["down_revision"])
    heads = set(revisions) - downs
    assert heads == {"20261231_progress_checkpoints"}
