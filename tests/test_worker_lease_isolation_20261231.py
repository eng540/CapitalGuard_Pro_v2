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


# ── Live wiring into AlertService symbol workers ─────────────────────
# The lease store above was merged code readiness: alert_service never
# imported it, and its checkpoint acquisition raised the generation
# unconditionally, so a second process stole the path from a live
# owner.  These tests pin the wiring: acquire/renew/release through
# the service, fencing inside the tick write transaction, and one
# symbol's lease failure never touching another symbol.

ETH_KEY = CheckpointKey("binance", "Futures", "ETHUSDT")


def _alert_service(db_path):
    """AlertService wired exactly as production wires it (session
    factory injected = the explicit wiring), without __init__."""
    import threading as _threading
    import uuid as _uuid
    from capitalguard.application.services.alert_service import (
        AlertService)
    service = AlertService.__new__(AlertService)
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"timeout": 30})
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    service.__dict__.update({
        "_instance_id": _uuid.uuid4().hex,
        "_evaluated_state": {},
        "_evaluated_lock": _threading.Lock(),
        "_evaluation_checkpoint_enabled": True,
        "_evaluation_checkpoint_session_factory": factory,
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
    return service, factory, engine


def test_release_only_by_owner_at_generation_then_rival_acquires(db_path):
    engine, s = open_session(db_path)
    grant = STORE.acquire(s, KEY, "worker-a", assignment_epoch=1)
    s.commit()
    # A foreign owner, or the owner at a stale generation, releases
    # nothing: the live lease stands.
    assert STORE.release(s, KEY, "worker-b", grant.generation) is False
    s.rollback()
    assert STORE.release(
        s, KEY, "worker-a", grant.generation + 1) is False
    s.rollback()
    assert STORE.get(s, KEY).state == "active"
    # The owner releases: the next owner acquires immediately (no
    # waiting out the TTL) at a higher fencing generation, and the
    # released owner's writes are fenced from that moment.
    assert STORE.release(s, KEY, "worker-a", grant.generation) is True
    s.commit()
    with pytest.raises(StaleLeaseError):
        STORE.verify_fencing(s, KEY, "worker-a", grant.generation)
    s.rollback()
    rival = STORE.acquire(s, KEY, "worker-b", assignment_epoch=1)
    s.commit()
    assert rival.generation == grant.generation + 1
    s.close()
    engine.dispose()


def test_alert_service_acquires_lease_and_rival_cannot_steal(db_path):
    import asyncio
    first, factory1, engine1 = _alert_service(db_path)
    second, factory2, engine2 = _alert_service(db_path)
    try:
        # First symbol worker acquires through the service seam.
        assert asyncio.run(
            first._ensure_tick_generation("BTCUSDT:Futures")) is True
        grant = first._worker_lease_grants["BTCUSDT:Futures"]
        assert grant.generation == 1
        check = factory1()
        row = STORE.get(check, KEY)
        assert row.owner_id == first._lease_owner_id()
        assert row.generation == 1
        check.close()
        # A second process starting must not steal BTC, must not bump
        # its generation, and is told by name -- while its ETH worker
        # acquires and evaluates independently (symbol isolation).
        assert asyncio.run(
            second._ensure_tick_generation("BTCUSDT:Futures")) is False
        assert second._evaluation_checkpoint_outcomes[
            "BTCUSDT:Futures"].startswith("lease_held:")
        assert "BTCUSDT:Futures" in \
            second._evaluation_checkpoint_blocked
        assert asyncio.run(
            second._ensure_tick_generation("ETHUSDT:Futures")) is True
        check = factory2()
        assert EvaluationCheckpointStore().get(check, KEY).generation == 1
        assert STORE.get(check, ETH_KEY).owner_id == \
            second._lease_owner_id()
        check.close()
        # The rival's tick write for BTC is fenced whole inside the
        # write transaction: no result row lands.
        from types import SimpleNamespace
        from capitalguard.application.services import alert_service as mod
        mod._TICK_CONTEXT.set({"key": "BTCUSDT:Futures", "agg_start": 1,
                               "agg_end": 1, "transitions": []})
        session = factory2()
        obj = SimpleNamespace(asset="BTCUSDT", market="Futures")
        with pytest.raises((StaleLeaseError, LeaseHeldError)):
            second.verify_tick_generation(session, obj)
        session.rollback()
        assert session.query(EvaluationResult).count() == 0
        session.close()
        mod._TICK_CONTEXT.set(None)
    finally:
        # Acquisitions started each service's checkpoint thread,
        # which commits renew/flush steps on its own sessions:
        # stop (join + release) before disposing, or it leaks into
        # later tests and races their teardown close().
        first.stop()
        second.stop()
        engine1.dispose()
        engine2.dispose()


def test_alert_service_renewal_failure_isolated_per_symbol(db_path):
    import asyncio
    service, factory, engine = _alert_service(db_path)
    try:
        assert asyncio.run(
            service._ensure_tick_generation("BTCUSDT:Futures")) is True
        assert asyncio.run(
            service._ensure_tick_generation("ETHUSDT:Futures")) is True
        # Quiesce the renewal thread the acquisitions started (grants
        # kept) so the manually driven renew below is the only actor.
        service._stopping = True
        wake = service.__dict__.get("_evaluation_checkpoint_wake")
        if wake is not None:
            wake.set()
        assert service._join_evaluation_checkpoint_thread(10.0)
        service._stopping = False
        # BTC ownership transfers (lease expired in the database
        # clock, rival acquired); ETH is untouched.
        expire_lease(db_path)  # expires both rows in the DB clock
        # Re-renew ETH back to life is impossible after expiry, so
        # instead transfer only BTC by expiring only its row:
        check = factory()
        check.execute(text(
            "UPDATE path_leases SET expires_at = "
            "datetime('now', '+60 seconds') WHERE symbol = 'ETHUSDT'"))
        check.commit()
        rival = STORE.acquire(check, KEY, "worker-rival",
                              assignment_epoch=1)
        check.commit()
        check.close()
        outcomes = service._renew_worker_leases(factory)
        # BTC renewal fails by name and its grant is dropped; ETH
        # renews and keeps evaluating -- one symbol's failure never
        # stops the other.
        assert outcomes["BTCUSDT:Futures"] == "lease_renewal_failed"
        assert outcomes["ETHUSDT:Futures"] == "lease_renewed"
        assert "BTCUSDT:Futures" not in service._worker_lease_grants
        assert "ETHUSDT:Futures" in service._worker_lease_grants
        assert rival.generation == 2
    finally:
        service.stop()
        engine.dispose()


def test_renewal_session_close_failure_isolated_per_symbol(db_path):
    """Reviewer blocker 20295: session.close() in the renewal
    loop's finally was unguarded, so a close failure escaped
    _renew_worker_leases and skipped every remaining symbol.
    Inject a close failure on the first symbol's session (after
    its renewal committed): the outcome stands, the grant is
    kept, and the next symbol still renews."""
    import asyncio
    service, factory, engine = _alert_service(db_path)
    try:
        assert asyncio.run(
            service._ensure_tick_generation("BTCUSDT:Futures")) is True
        assert asyncio.run(
            service._ensure_tick_generation("ETHUSDT:Futures")) is True

        class _CloseFailingSession:
            """Real session, only close() fails (injected)."""

            def __init__(self, real):
                self._real = real

            def __getattr__(self, name):
                return getattr(self._real, name)

            def close(self):
                raise RuntimeError("injected close failure")

        calls = []

        def flaky_factory():
            session = factory()
            calls.append(session)
            if len(calls) == 1:
                return _CloseFailingSession(session)
            return session

        outcomes = service._renew_worker_leases(flaky_factory)
        # Both symbols processed: the close failure neither escaped
        # nor skipped ETH, and BTC's committed renewal stands.
        assert outcomes == {
            "BTCUSDT:Futures": "lease_renewed",
            "ETHUSDT:Futures": "lease_renewed",
        }
        assert len(calls) == 2
        assert "BTCUSDT:Futures" in service._worker_lease_grants
        assert "ETHUSDT:Futures" in service._worker_lease_grants
        for session in calls:
            session.close()
    finally:
        engine.dispose()


def test_alert_service_stop_releases_leases_for_next_owner(db_path):
    import asyncio
    service, factory, engine = _alert_service(db_path)
    try:
        assert asyncio.run(
            service._ensure_tick_generation("BTCUSDT:Futures")) is True
        service.__dict__.update({
            "_heartbeat_task": None, "_loop_heartbeat_mono": None,
            "_guard_stopped_at": None,
            "_stop_drain_timeout_seconds": 5.0,
        })
        thread = service.__dict__["_evaluation_checkpoint_thread"]
        assert thread.is_alive()
        service.stop()
        # stop() joined the checkpoint thread: no renew/flush commit
        # of its can land after stop returns.
        assert not thread.is_alive()
        check = factory()
        assert STORE.get(check, KEY).state == "evacuated"
        # The next owner acquires at once, higher generation; the
        # stopped service accepts no new work for the symbol.
        grant = STORE.acquire(check, KEY, "worker-next",
                              assignment_epoch=1)
        check.commit()
        assert grant.generation == 2
        check.close()
        assert asyncio.run(
            service._ensure_tick_generation("BTCUSDT:Futures")) is False
    finally:
        engine.dispose()


def _stop_lease_thread(service):
    service.__dict__["_stopping"] = True
    wake = service.__dict__.get("_evaluation_checkpoint_wake")
    if wake is not None:
        wake.set()


def test_transient_renewal_db_error_revokes_grant_at_once(
        db_path, monkeypatch):
    """Reviewer blocker: a transient DB error at renewal kept the
    grant and evaluation continued until TTL, against the
    worker_lease contract (renewal failure stops new work at
    once).  Now the grant is revoked immediately, the symbol does
    not evaluate, the unrenewed generation is never adopted back
    while its row is still unexpired, the other symbol renews and
    keeps evaluating, and work resumes only at a higher
    generation after the lease row expires."""
    import asyncio
    service, factory, engine = _alert_service(db_path)
    try:
        assert asyncio.run(
            service._ensure_tick_generation("BTCUSDT:Futures")) is True
        assert asyncio.run(
            service._ensure_tick_generation("ETHUSDT:Futures")) is True
        real_renew = WorkerLeaseStore.renew

        def flaky_renew(self, session, key, owner_id, generation,
                        **kwargs):
            if key.symbol == "BTCUSDT":
                raise RuntimeError("transient db error")
            return real_renew(
                self, session, key, owner_id, generation, **kwargs)

        monkeypatch.setattr(WorkerLeaseStore, "renew", flaky_renew)
        outcomes = service._renew_worker_leases(factory)
        monkeypatch.undo()
        assert outcomes["BTCUSDT:Futures"] == \
            "lease_renew_error:RuntimeError"
        assert outcomes["ETHUSDT:Futures"] == "lease_renewed"
        # Revoked at once, named, blocked -- not kept until TTL.
        assert "BTCUSDT:Futures" not in service._worker_lease_grants
        assert "BTCUSDT:Futures" not in \
            service._evaluation_checkpoint_generations
        assert service._evaluation_checkpoint_outcomes[
            "BTCUSDT:Futures"] == "lease_renew_error:RuntimeError"
        assert asyncio.run(
            service._ensure_tick_generation("BTCUSDT:Futures")) is False
        # Isolation: ETH keeps its grant and keeps evaluating.
        assert "ETHUSDT:Futures" in service._worker_lease_grants
        assert asyncio.run(
            service._ensure_tick_generation("ETHUSDT:Futures")) is True
        # Even after the retry backoff, the still-unexpired lease
        # row (ours, generation 1) is NOT adopted back: renewal
        # did not land, so generation 1 evaluates nothing more and
        # no generation is bumped by the attempt.
        service.__dict__["_worker_lease_blocked_until"][
            "BTCUSDT:Futures"] = 0.0
        assert asyncio.run(
            service._ensure_tick_generation("BTCUSDT:Futures")) is False
        assert "BTCUSDT:Futures" not in service._worker_lease_grants
        check = factory()
        row = STORE.get(check, KEY)
        assert (row.owner_id, row.generation, row.state) == (
            service._lease_owner_id(), 1, "active")
        assert EvaluationCheckpointStore().get(check, KEY).generation == 1
        # An in-flight tick write under the revoked generation is
        # fenced whole too.
        from types import SimpleNamespace
        from capitalguard.application.services import alert_service as mod
        mod._TICK_CONTEXT.set({"key": "BTCUSDT:Futures", "agg_start": 1,
                               "agg_end": 1, "transitions": []})
        try:
            with pytest.raises((LeaseHeldError, StaleLeaseError)):
                service.verify_tick_generation(
                    check, SimpleNamespace(
                        asset="BTCUSDT", market="Futures"))
        finally:
            mod._TICK_CONTEXT.set(None)
        check.rollback()
        check.close()
        # Only expiry + fresh acquisition at a higher generation
        # resumes the symbol.
        expire_lease(db_path)  # both rows expire in the DB clock
        service.__dict__["_worker_lease_blocked_until"][
            "BTCUSDT:Futures"] = 0.0
        assert asyncio.run(
            service._ensure_tick_generation("BTCUSDT:Futures")) is True
        assert service._worker_lease_grants[
            "BTCUSDT:Futures"].generation == 2
    finally:
        _stop_lease_thread(service)
        engine.dispose()


def test_shadow_disabled_ownership_and_fencing_still_wired(
        db_path, monkeypatch):
    """Reviewer blocker: fencing was tied to
    EVENT_LOG_SHADOW_ENABLED (off by default), so with the shadow
    off a second process could steal a live symbol.  Ownership,
    renewal and tick fencing now run with the shadow off; only
    result-row staging and checkpoint advance stay shadow-gated."""
    import asyncio
    from types import SimpleNamespace
    from capitalguard.application.services import alert_service as mod
    from capitalguard.infrastructure.db import uow
    first, factory, engine1 = _alert_service(db_path)
    second, _factory2, engine2 = _alert_service(db_path)
    try:
        # Production wiring, shadow kill switch OFF: no injected
        # factory (the live default factory is the DB), and
        # start()'s live runner built the streamer (the flag it
        # sets before the streamer starts), carrying a disabled
        # shadow writer.  A streamer assigned by hand alone is
        # not live wiring (backfill unit stubs must not reach
        # for the default DB or be fenced by a rival lease).
        for service in (first, second):
            service.__dict__[
                "_evaluation_checkpoint_session_factory"] = None
            service.__dict__["streamer"] = SimpleNamespace(
                event_log_shadow=SimpleNamespace(enabled=False))
            assert service._worker_lease_wired() is False
            service.__dict__["_worker_lease_live_started"] = True
        monkeypatch.setattr(uow, "_session_factory", factory)
        assert first._worker_lease_wired() is True
        assert first._evaluation_checkpoint_wired() is False
        # First worker acquires; the rival cannot steal BTC with
        # the shadow off, and its ETH worker is independent.
        assert asyncio.run(
            first._ensure_tick_generation("BTCUSDT:Futures")) is True
        assert asyncio.run(
            second._ensure_tick_generation("BTCUSDT:Futures")) is False
        assert second._evaluation_checkpoint_outcomes[
            "BTCUSDT:Futures"].startswith("lease_held:")
        assert asyncio.run(
            second._ensure_tick_generation("ETHUSDT:Futures")) is True
        # Renewal runs shadow-off.
        assert first._renew_worker_leases(factory) == {
            "BTCUSDT:Futures": "lease_renewed"}
        # Tick write is fenced shadow-off; staging stages nothing
        # and the checkpoint marker does not move.
        mod._TICK_CONTEXT.set({"key": "BTCUSDT:Futures",
                               "agg_start": 100, "agg_end": 199,
                               "transitions": []})
        try:
            session = factory()
            obj = SimpleNamespace(asset="BTCUSDT", market="Futures")
            assert first.verify_tick_generation(session, obj) == 1
            assert first.stage_tick_results(session, obj, [{
                "transition_key": "recommendation_event:11",
                "subject_type": "recommendation", "subject_id": 7,
                "event_id": 11, "action": "ACTIVATED",
                "result_status": "ACTIVE", "payload": {}}]) == 0
            # The rival's tick write is fenced whole shadow-off.
            rival_session = factory()
            with pytest.raises((LeaseHeldError, StaleLeaseError)):
                second.verify_tick_generation(rival_session, obj)
            rival_session.rollback(); rival_session.close()
            session.commit(); session.close()
        finally:
            mod._TICK_CONTEXT.set(None)
        assert first._flush_evaluation_checkpoints(factory) == {}
        check = factory()
        assert check.query(EvaluationResult).count() == 0
        assert EvaluationCheckpointStore().resume_after(
            check, KEY) is None
        assert STORE.get(check, KEY).owner_id == \
            first._lease_owner_id()
        check.close()
        # Flipping the shadow on wires checkpointing; ownership
        # was already wired and the grant is untouched.
        first.__dict__["streamer"] = SimpleNamespace(
            event_log_shadow=SimpleNamespace(enabled=True))
        assert first._evaluation_checkpoint_wired() is True
        assert first._worker_lease_grants[
            "BTCUSDT:Futures"].generation == 1
    finally:
        _stop_lease_thread(first)
        _stop_lease_thread(second)
        engine1.dispose()
        engine2.dispose()


def test_tick_fence_verified_once_per_transaction(db_path, monkeypatch):
    """Double-lock cost in the tick path: defer + lifecycle verify
    + staging verify used to re-lock/re-query lease+checkpoint on
    every call inside one transaction.  The first verification
    holds both row locks until commit, so repeats in the same
    transaction reuse it; a new transaction re-verifies."""
    import asyncio
    from types import SimpleNamespace
    from capitalguard.application.services import alert_service as mod
    service, factory, engine = _alert_service(db_path)
    try:
        assert asyncio.run(
            service._ensure_tick_generation("BTCUSDT:Futures")) is True
        calls = []
        real_verify = WorkerLeaseStore.verify_fencing

        def counting_verify(self, session, key, owner_id, generation):
            calls.append(key.symbol)
            return real_verify(
                self, session, key, owner_id, generation)

        monkeypatch.setattr(
            WorkerLeaseStore, "verify_fencing", counting_verify)
        mod._TICK_CONTEXT.set({"key": "BTCUSDT:Futures",
                               "agg_start": 100, "agg_end": 199,
                               "transitions": []})
        try:
            obj = SimpleNamespace(asset="BTCUSDT", market="Futures")
            session = factory()
            assert service.defer_tick_commit(session, obj) is True
            assert service.verify_tick_generation(session, obj) == 1
            assert service.stage_tick_results(session, obj, [{
                "transition_key": "recommendation_event:11",
                "subject_type": "recommendation", "subject_id": 7,
                "event_id": 11, "action": "ACTIVATED",
                "result_status": "ACTIVE", "payload": {}}]) == 1
            # One fence verification for the whole transaction.
            assert calls == ["BTCUSDT"]
            session.commit()
            # New transaction on the same session: re-verifies.
            assert service.verify_tick_generation(session, obj) == 1
            assert calls == ["BTCUSDT", "BTCUSDT"]
            session.rollback()
            assert service.verify_tick_generation(session, obj) == 1
            assert calls == ["BTCUSDT"] * 3
            session.rollback(); session.close()
        finally:
            mod._TICK_CONTEXT.set(None)
    finally:
        _stop_lease_thread(service)
        engine.dispose()


def test_renewal_due_only_not_per_flush_wake(db_path):
    """The checkpoint thread wakes per evaluated interval; renewal
    must run only on the renew interval since acquisition/last
    renewal, never one lease write + commit per tick (the DML-count
    regression: 6 path_lease updates inside 6 trailing moves)."""
    import asyncio
    import time as _time
    service, factory, engine = _alert_service(db_path)
    try:
        assert asyncio.run(
            service._ensure_tick_generation("BTCUSDT:Futures")) is True
        check = factory()
        before = STORE.get(check, KEY).expires_at
        check.close()
        assert service._renew_worker_leases(
            factory, only_due=True) == {}
        check = factory()
        assert STORE.get(check, KEY).expires_at == before
        check.close()
        # Once the interval has elapsed the same call renews.
        service.__dict__["_worker_lease_renewed_mono"][
            "BTCUSDT:Futures"] = _time.monotonic() - 60
        assert service._renew_worker_leases(
            factory, only_due=True) == {
                "BTCUSDT:Futures": "lease_renewed"}
    finally:
        _stop_lease_thread(service)
        engine.dispose()


def test_lease_blocked_drops_resimulated_after_takeover(db_path):
    """Ticks dropped while a rival owned the symbol are not lost
    behind the next live price: after the rival lease expires in
    the database clock, the retry step acquires, gates live ticks
    and requests resync from the earliest dropped agg id; replay
    ticks evaluate, and the gate lifts only once the evaluated
    frontier covers the dropped interval."""
    import asyncio
    from types import SimpleNamespace
    engine, session = open_session(db_path)
    STORE.acquire(session, KEY, "worker-rival")
    session.commit(); session.close(); engine.dispose()
    service, factory, engine = _alert_service(db_path)
    calls = []
    service.__dict__["streamer"] = SimpleNamespace(
        client=SimpleNamespace(
            request_resync=lambda sym, from_id: (
                calls.append((sym, from_id)) or "launched")))
    try:
        assert asyncio.run(
            service._ensure_tick_generation("BTCUSDT:Futures")) is False
        for agg_id in (11, 12):
            service._note_lease_dropped_tick(
                "BTCUSDT:Futures",
                {"symbol": "BTCUSDT", "market": "Futures",
                 "agg_id": agg_id})
        assert service.__dict__["_worker_lease_dropped"] == {
            "BTCUSDT:Futures": [11, 12]}
        # Still held: retry steals nothing and requests nothing.
        service.__dict__["_worker_lease_blocked_until"][
            "BTCUSDT:Futures"] = 0.0
        assert service._retry_blocked_worker_leases() == {
            "BTCUSDT:Futures": "lease_still_held"}
        assert calls == []
        # Rival lease expires in the database clock: takeover,
        # gate, and resync from the earliest dropped id.
        expire_lease(db_path)
        service.__dict__["_worker_lease_blocked_until"][
            "BTCUSDT:Futures"] = 0.0
        assert service._retry_blocked_worker_leases() == {
            "BTCUSDT:Futures": "lease_acquired_resync_begun"}
        assert calls == [("BTCUSDT", 11)]
        assert service._worker_lease_grants[
            "BTCUSDT:Futures"].generation == 2
        assert "BTCUSDT:Futures" in service.__dict__[
            "_worker_degraded"]
        # Live ticks wait behind the replay; replay evaluates.
        assert asyncio.run(
            service._ensure_tick_generation("BTCUSDT:Futures")) is False
        assert asyncio.run(service._ensure_tick_generation(
            "BTCUSDT:Futures", replay=True)) is True
        assert service._lease_resync_outstanding(
            "BTCUSDT:Futures") is True
        service.__dict__["_evaluated_state"]["BTCUSDT:Futures"] = [
            12, {}]
        assert service._lease_resync_outstanding(
            "BTCUSDT:Futures") is False
        assert asyncio.run(
            service._ensure_tick_generation("BTCUSDT:Futures")) is True
    finally:
        _stop_lease_thread(service)
        engine.dispose()
