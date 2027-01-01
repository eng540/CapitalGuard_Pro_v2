"""Live integration of the three architecture heads (2027-01-01).

Pins the reviewer blockers and the activation boundaries wired on
the integration head: lease generation actually passed to the
boot resumer, absent evidence probe never orphans, gap-sink
failure retries, alert wiring order (sink before streamer start),
real providers, and the default-off evaluation flag.
"""
import asyncio
import inspect
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.evaluation_checkpoint import (
    CheckpointKey)
from capitalguard.application.services.progress_checkpoints import (
    ProgressCheckpointStore, ProgressPoint, ReceiptInput)
from capitalguard.application.services.boot_resume_wiring import (
    resume_scopes_with_lease)
from capitalguard.application.services.progress_resumer import (
    BootProgressResumer, existing_financial_proof_provider)
from capitalguard.application.services.worker_lease import (
    LeaseGrant, StaleLeaseError, WorkerLeaseStore)
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
    EvaluationCheckpoint, EvaluationIntervalDeposit, EvaluationResult)
from capitalguard.infrastructure.db.models.event_log import (
    MarketEventBatchHead, MarketEventLog, MarketEventLogAnchor)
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
          PathLease.__table__]


@pytest.fixture()
def factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/integration.db")
    Base.metadata.create_all(engine, tables=TABLES)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


def _old_pending_manifest(factory):
    session = factory()
    progress = ProgressCheckpointStore()
    progress.declare_archive_intent(
        session, KEY, start=1, end=20, object_key="evidence/btc/old",
        object_fingerprint="e" * 64, object_size=10)
    manifest = session.query(EvidenceManifest).one()
    manifest.created_at = datetime.now(timezone.utc) - timedelta(hours=2)
    session.commit()
    session.close()
    return progress


def test_absent_probe_never_orphans_old_pending_manifest(factory):
    progress = _old_pending_manifest(factory)
    session = factory()
    before = progress.snapshot(session, KEY).bound(
        ProgressPoint.EVIDENCE_COMPLETE)
    problems = progress.reconcile_manifests(session, KEY,
                                            object_probe=None)
    session.commit()
    manifest = session.query(EvidenceManifest).one()
    assert manifest.status == "PENDING"  # no conversion without proof
    assert problems == (
        "evidence_manifest_probe_unavailable:evidence/btc/old",)
    assert progress.snapshot(session, KEY).bound(
        ProgressPoint.EVIDENCE_COMPLETE) == before  # coverage untouched
    session.close()


def test_failing_probe_is_unavailable_not_confirmed_absence(factory):
    progress = _old_pending_manifest(factory)

    def boom(_key):
        raise RuntimeError("archive down")

    session = factory()
    problems = progress.reconcile_manifests(session, KEY,
                                            object_probe=boom)
    session.commit()
    assert session.query(EvidenceManifest).one().status == "PENDING"
    assert problems == (
        "evidence_manifest_probe_unavailable:evidence/btc/old",)
    session.close()


def test_confirmed_absence_still_orphans(factory):
    progress = _old_pending_manifest(factory)
    session = factory()
    problems = progress.reconcile_manifests(
        session, KEY, object_probe=lambda _key: None)
    session.commit()
    assert session.query(EvidenceManifest).one().status == "ORPHAN"
    assert problems == ("evidence_manifest_orphan:evidence/btc/old",)
    session.close()


def test_absent_probe_names_fresh_pending_manifest(factory):
    # Provider unavailable is named at once, not only after the
    # orphan TTL: a fresh PENDING manifest keeps its status (no
    # ORPHAN conversion) and coverage is untouched.
    session = factory()
    progress = ProgressCheckpointStore()
    progress.declare_archive_intent(
        session, KEY, start=1, end=20, object_key="evidence/btc/fresh",
        object_fingerprint="e" * 64, object_size=10)
    session.commit()
    before = progress.snapshot(session, KEY).bound(
        ProgressPoint.EVIDENCE_COMPLETE)
    problems = progress.reconcile_manifests(session, KEY,
                                            object_probe=None)
    session.commit()
    assert session.query(EvidenceManifest).one().status == "PENDING"
    assert problems == (
        "evidence_manifest_probe_unavailable:evidence/btc/fresh",)
    assert progress.snapshot(session, KEY).bound(
        ProgressPoint.EVIDENCE_COMPLETE) == before
    session.close()


def _committed_manifest(factory):
    session = factory()
    progress = ProgressCheckpointStore()
    progress.record_received(session, KEY, [ReceiptInput(
        1, 20, "a" * 64, "live", 1000)])
    progress.declare_archive_intent(
        session, KEY, start=1, end=20,
        object_key="evidence/btc/committed",
        object_fingerprint="e" * 64, object_size=10)
    _state, problems = progress.commit_evidence_manifest(
        session, KEY, object_key="evidence/btc/committed",
        readback_fingerprint="e" * 64, readback_size=10)
    assert problems == ()
    session.commit()
    assert progress.snapshot(session, KEY).bound(
        ProgressPoint.EVIDENCE_COMPLETE) == 20
    session.close()
    return progress


def test_absent_probe_names_committed_manifest_coverage_kept(factory):
    # COMMITTED without a probe enters reconciliation: the missing
    # provider is a named blocker, the manifest is not regressed
    # and proven evidence coverage is not lowered.
    progress = _committed_manifest(factory)
    session = factory()
    problems = progress.reconcile_manifests(session, KEY,
                                            object_probe=None)
    session.commit()
    assert session.query(EvidenceManifest).one().status == "COMMITTED"
    assert problems == (
        "evidence_manifest_probe_unavailable:evidence/btc/committed",)
    assert progress.snapshot(session, KEY).bound(
        ProgressPoint.EVIDENCE_COMPLETE) == 20
    session.close()


def test_absent_probe_names_scope_without_manifests(factory):
    # A scope with no manifests at all still returns the named
    # provider blocker instead of silently passing evidence
    # completeness, and it surfaces as a resumer blocker.
    progress = ProgressCheckpointStore()
    session = factory()
    problems = progress.reconcile_manifests(session, KEY,
                                            object_probe=None)
    session.commit()
    session.close()
    assert problems == (
        "evidence_manifest_probe_unavailable:scope:"
        "binance:Futures:BTCUSDT:no_manifests",)
    report = resume_scopes_with_lease(
        factory, BootProgressResumer(factory), [KEY],
        lease_owner_id="boot:test")[KEY.scope]
    assert problems[0] in report.blockers
    assert problems[0] not in report.reconciled


def test_failing_probe_names_fresh_pending_and_committed(factory):
    # A probe that raises is provider-unavailable for both a fresh
    # PENDING and a COMMITTED manifest: named, statuses and proven
    # coverage untouched, nothing orphaned or regressed.
    progress = _committed_manifest(factory)
    session = factory()
    progress.declare_archive_intent(
        session, KEY, start=21, end=30, object_key="evidence/btc/fresh",
        object_fingerprint="f" * 64, object_size=10)
    session.commit()

    def boom(_key):
        raise RuntimeError("archive down")

    problems = progress.reconcile_manifests(session, KEY,
                                            object_probe=boom)
    session.commit()
    statuses = {m.object_key: m.status
                for m in session.query(EvidenceManifest).all()}
    assert statuses == {"evidence/btc/committed": "COMMITTED",
                        "evidence/btc/fresh": "PENDING"}
    assert set(problems) == {
        "evidence_manifest_probe_unavailable:evidence/btc/committed",
        "evidence_manifest_probe_unavailable:evidence/btc/fresh"}
    assert progress.snapshot(session, KEY).bound(
        ProgressPoint.EVIDENCE_COMPLETE) == 20
    session.close()


def _wired_alert(factory=None, *, shadow_enabled=True):
    alert = object.__new__(AlertService)
    alert.__dict__.update({
        "_instance_id": "reviewer-blockers",
        "_stopping": False,
        "_evaluation_checkpoint_enabled": True,
        "_evaluation_checkpoint_session_factory": factory,
        "_evaluation_checkpoint_generations": {},
        "_evaluation_checkpoint_outcomes": {},
        "_evaluation_checkpoint_blocked": set(),
        "_worker_lease_grants": {},
        "_worker_lease_blocked_until": {},
        "_evaluated_state": {},
        "_evaluated_lock": threading.Lock(),
        "_evaluation_result_buffer": {},
        "_bg_loop": None,
        "_bg_thread": None,
        "streamer": SimpleNamespace(event_log_shadow=SimpleNamespace(
            enabled=shadow_enabled)),
    })
    return alert


def _quiesce_checkpoint_thread(alert):
    """Stop the renewal thread an acquisition started, without
    releasing the grants, so a manually driven renew/flush is the
    only actor (the thread's 5s step otherwise races the manual
    call and can clear the very block under test)."""
    alert._stopping = True
    wake = alert.__dict__.get("_evaluation_checkpoint_wake")
    if wake is not None:
        wake.set()
    assert alert._join_evaluation_checkpoint_thread(10.0)
    alert._stopping = False


def test_transient_renewal_error_isolated_and_stops_acceptance(
        factory, monkeypatch):
    # One symbol's transient renewal error drops only its grant,
    # names it and stops it accepting new work; the other symbol
    # renews and keeps evaluating.
    alert = _wired_alert(factory)
    assert asyncio.run(
        alert._ensure_tick_generation("BTCUSDT:Futures")) is True
    assert asyncio.run(
        alert._ensure_tick_generation("ETHUSDT:Futures")) is True
    _quiesce_checkpoint_thread(alert)
    original_renew = WorkerLeaseStore.renew

    def flaky_renew(self, session, key, owner_id, generation, **kw):
        if key.symbol == "BTCUSDT":
            raise RuntimeError("transient db error")
        return original_renew(
            self, session, key, owner_id, generation, **kw)

    monkeypatch.setattr(WorkerLeaseStore, "renew", flaky_renew)
    outcomes = alert._renew_worker_leases(factory)
    assert outcomes == {
        "BTCUSDT:Futures": "lease_renew_error:RuntimeError",
        "ETHUSDT:Futures": "lease_renewed"}
    assert "BTCUSDT:Futures" not in alert._worker_lease_grants
    assert "ETHUSDT:Futures" in alert._worker_lease_grants
    assert "BTCUSDT:Futures" in alert._evaluation_checkpoint_blocked
    assert alert._evaluation_checkpoint_outcomes[
        "BTCUSDT:Futures"] == "lease_renew_error:RuntimeError"
    # Acceptance stopped for the failed symbol only.
    assert asyncio.run(
        alert._ensure_tick_generation("BTCUSDT:Futures")) is False
    assert asyncio.run(
        alert._ensure_tick_generation("ETHUSDT:Futures")) is True
    alert.stop()


def test_shadow_off_old_grant_holder_does_not_pass_fence(factory):
    # Turning the shadow flag off must not let a stale grant holder
    # pass before the fence check: tick acceptance and the write
    # fence both refuse it named, while a never-wired holder (no
    # grant) keeps the legacy unwired behaviour.
    alert = _wired_alert(None, shadow_enabled=True)
    grant = LeaseGrant(KEY, alert._lease_owner_id(), 3, 1, "shard")
    alert._worker_lease_grants["BTCUSDT:Futures"] = grant
    alert._evaluation_checkpoint_generations["BTCUSDT:Futures"] = 3
    assert asyncio.run(
        alert._ensure_tick_generation("BTCUSDT:Futures")) is True
    # Shadow kill switch off: the old holder no longer passes.
    alert.streamer = SimpleNamespace(
        event_log_shadow=SimpleNamespace(enabled=False))
    assert alert._evaluation_checkpoint_wired() is False
    assert asyncio.run(
        alert._ensure_tick_generation("BTCUSDT:Futures")) is False
    assert alert._evaluation_checkpoint_outcomes[
        "BTCUSDT:Futures"].startswith("lease_fence_unwired")
    from capitalguard.application.services import alert_service as mod
    mod._TICK_CONTEXT.set({"key": "BTCUSDT:Futures", "agg_start": 1,
                           "agg_end": 1, "transitions": []})
    try:
        obj = SimpleNamespace(asset="BTCUSDT", market="Futures")
        session = factory()
        try:
            with pytest.raises(StaleLeaseError):
                alert.verify_tick_generation(session, obj)
            session.rollback()
            with pytest.raises(StaleLeaseError):
                alert.stage_tick_results(session, obj, [{
                    "transition_key": "recommendation_event:11",
                    "subject_type": "recommendation", "subject_id": 7,
                    "event_id": 11, "action": "ACTIVATED",
                    "result_status": "ACTIVE", "payload": {}}])
            session.rollback()
        finally:
            session.close()
    finally:
        mod._TICK_CONTEXT.set(None)
    # No grant held: shadow off is the unchanged legacy path.
    legacy = _wired_alert(None, shadow_enabled=False)
    assert asyncio.run(
        legacy._ensure_tick_generation("BTCUSDT:Futures")) is True


def test_gap_sink_failure_clears_dedupe_and_retries():
    from capitalguard.infrastructure.market.ws_client import (
        BinanceWSClient)
    client = BinanceWSClient(rest_get=AsyncMock(return_value=[]))
    client._last_agg_id["BTCUSDT"] = 1000
    client._observed_head["BTCUSDT"] = 1010
    client._gap_time_hint["BTCUSDT"] = (1000, 2000)
    calls = []

    def flaky(payload):
        calls.append(payload)
        if len(calls) == 1:
            raise RuntimeError("transient sink failure")

    client.set_gap_sink(flaky)
    client._notify_gap("BTCUSDT", "id_jump")
    assert len(calls) == 1
    # Same episode re-detected: the notice retries, not swallowed.
    client._notify_gap("BTCUSDT", "id_jump")
    assert len(calls) == 2
    # Delivered now: dedupe holds again.
    client._notify_gap("BTCUSDT", "id_jump")
    assert len(calls) == 2


def test_boot_wiring_passes_lease_generation_and_releases(factory):
    resumer = BootProgressResumer(factory)
    seen = {}
    original = resumer.resume_scope

    def spy(key, *, generation=None, frontier_agg_id=None):
        session = factory()
        try:
            lease = WorkerLeaseStore().get(session, key)
            seen["lease_generation"] = lease.generation
            seen["lease_owner"] = lease.owner_id
            seen["lease_state"] = lease.state
        finally:
            session.close()
        seen["passed_generation"] = generation
        return original(key, generation=generation,
                        frontier_agg_id=frontier_agg_id)

    resumer.resume_scope = spy
    reports = resume_scopes_with_lease(
        factory, resumer, [KEY], lease_owner_id="boot:test")
    report = reports[KEY.scope]
    # The generation resume_scope fenced with IS the lease grant's.
    assert seen["passed_generation"] is not None
    assert seen["passed_generation"] == seen["lease_generation"]
    assert seen["lease_owner"] == "boot:test"
    assert seen["lease_state"] == "active"
    assert report.generation == seen["passed_generation"]
    # Released after resume: the live worker acquires next, higher.
    session = factory()
    try:
        grant = WorkerLeaseStore().acquire(session, KEY, "alert:live")
        session.commit()
        assert grant.generation > report.generation
    finally:
        session.close()


def test_boot_wiring_never_fences_live_owner(factory):
    session = factory()
    grant = WorkerLeaseStore().acquire(session, KEY, "alert:live")
    session.commit()
    session.close()
    resumer = BootProgressResumer(factory)
    reports = resume_scopes_with_lease(
        factory, resumer, [KEY], lease_owner_id="boot:test")
    report = reports[KEY.scope]
    assert report.generation is None
    assert report.blockers[0].startswith("lease_held_by_live_owner:")
    # The live owner's generation was not bumped by boot resume.
    session = factory()
    try:
        lease = WorkerLeaseStore().get(session, KEY)
        assert lease.generation == grant.generation
        assert lease.owner_id == "alert:live"
    finally:
        session.close()


def test_financial_proof_only_no_transition(factory):
    session = factory()
    session.add(EvaluationResult(
        venue="binance", market="Futures", symbol="BTCUSDT",
        agg_start=1, agg_end=10, transition_key="evaluated:1-10",
        subject_type="interval", action="evaluated",
        fingerprint="f" * 64, generation=1))
    session.commit()
    session.close()
    proof = existing_financial_proof_provider(factory)
    assert proof(KEY, 1, 10) == ((), True)
    session = factory()
    session.add(EvaluationResult(
        venue="binance", market="Futures", symbol="BTCUSDT",
        agg_start=5, agg_end=5,
        transition_key="recommendation_event:9",
        subject_type="recommendation", action="stop_hit",
        fingerprint="a" * 64, generation=1))
    session.commit()
    session.close()
    # Transition present, no interval->outbox link: named hole.
    assert proof(KEY, 1, 10) is None


def test_alert_wires_gap_sink_before_streamer_start():
    source = inspect.getsource(AlertService.start)
    sink_at = source.index("streamer.set_gap_sink(service.on_gap_detected)")
    start_at = source.index("self.streamer.start(loop=loop)")
    assert sink_at < start_at
    assert "_selective_recovery_scheduler_loop" in source


def _bare_alert():
    alert = object.__new__(AlertService)
    alert.active_triggers = {"BTCUSDT:Futures": [{
        "id": 7, "side": "LONG", "entry": "100",
        "stop_loss": "90",
        "targets": [{"price": "110"}, {"price": "120"}]}]}
    alert._index_built_at = 1.0
    return alert


def test_snapshots_without_db_proof_carry_no_levels_or_flags(
        monkeypatch):
    # Levels are proven from the DB row + event ledger or not at
    # all (legacy batch): the index trigger alone proves nothing,
    # so an unproven snapshot carries no influencers and every
    # proof flag stays False -- no candle is excluded on trust.
    # The DB-proven shape (levels + flags) is pinned in
    # test_selective_legacy_20270101.  The DB read is pinned to
    # "row absent" here so the test never depends on whatever a
    # shared CI database happens to contain.
    import capitalguard.application.services.alert_service as alerts

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, model, item_id):
            return None

    monkeypatch.setattr(alerts, "session_scope", lambda: _Session())
    alert = _bare_alert()
    gap = SimpleNamespace(market="futures", symbol="BTCUSDT",
                          start_time_ms=0, end_time_ms_exclusive=60_000)
    snapshots = alert._selective_snapshots_for(gap)
    assert len(snapshots) == 1
    snap = snapshots[0]
    assert snap.influencers == ()
    assert snap.start_state_proven is False
    assert snap.conditions_versioned_throughout is False
    assert snap.external_events_resolved is False


def test_snapshots_unbuilt_index_is_named_boundary():
    alert = _bare_alert()
    alert._index_built_at = None
    gap = SimpleNamespace(market="futures", symbol="BTCUSDT")
    with pytest.raises(RuntimeError, match="trigger_index_not_built"):
        alert._selective_snapshots_for(gap)


def test_fetch_candles_final_trade_only():
    alert = _bare_alert()
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    start_ms = now_ms - now_ms % 60_000 - 120_000
    rows = []
    for offset in (0, 60_000, 120_000):
        open_ms = start_ms + offset
        rows.append(SimpleNamespace(
            open_time=datetime.fromtimestamp(open_ms / 1000,
                                             tz=timezone.utc),
            open=Decimal("100"), high=Decimal("101"),
            low=Decimal("99"), close=Decimal("100.5"),
            volume=Decimal("10"), close_time_ms=open_ms + 59_999))
    alert._selective_candle_client = SimpleNamespace(
        get_historical_ohlcv=lambda **kw: rows)
    gap = SimpleNamespace(
        venue="binance", market="futures", symbol="BTCUSDT",
        start_time_ms=start_ms, end_time_ms_exclusive=start_ms + 180_000)
    candles = alert._selective_fetch_candles(gap)
    assert [c.is_final for c in candles] == [True, True, False]
    assert all(c.price_type == "TRADE" for c in candles)


def test_engine_evaluate_holds_candle_proven_period():
    alert = _bare_alert()
    from capitalguard.domain.selective_recovery import (
        PeriodClass, PeriodVerdict, ProofPlan)
    plan = ProofPlan(
        gap_scope=("binance", "futures", "BTCUSDT"),
        periods=(PeriodVerdict(0, 60_000,
                               PeriodClass.CANDLE_PROVEN),),
        capture_tasks=(), coverage_complete=True)
    gap = SimpleNamespace(market="futures", symbol="BTCUSDT")
    assert alert._selective_engine_evaluate(gap, plan, []) is None


def test_stop_joins_checkpoint_thread_no_commit_after_return(factory):
    # The checkpoint thread renews/flushes on its own sessions and
    # commits them: stop() must join it before returning (and before
    # releasing leases), or its commit() races the caller's teardown
    # close() of those sessions/engine. A late interval note after
    # stop must not restart it.
    alert = _wired_alert(factory)
    alert.__dict__.update({
        "_evaluated_state": {},
        "_evaluated_lock": threading.Lock(),
        "_evaluation_result_buffer": {},
        "_bg_loop": None,
        "_bg_thread": None,
        "streamer": None,
    })
    alert._note_evaluated_interval("BTCUSDT:Futures", 100, 199)
    thread = alert.__dict__["_evaluation_checkpoint_thread"]
    assert thread.is_alive()
    assert alert.stop() is True
    assert not thread.is_alive()
    assert "stop_checkpoint_thread_join_timeout" not in \
        alert.__dict__.get("_stop_drain_errors", [])
    alert._note_evaluated_interval("BTCUSDT:Futures", 200, 299)
    assert alert.__dict__["_evaluation_checkpoint_thread"] is thread
    assert not thread.is_alive()


def test_concurrent_schedule_creates_exactly_one_checkpoint_thread(
        factory):
    # Symbol workers schedule from many threads at once: creation
    # is serialized, so exactly one checkpoint thread exists --
    # never a second, overwritten and unjoinable, committing
    # renew/flush steps beside the first.
    alert = _wired_alert(factory)
    alert.__dict__.update({"_bg_loop": None, "_bg_thread": None,
                           "streamer": None})
    created = []
    release = threading.Event()

    def loop_stub():
        created.append(threading.current_thread())
        release.wait(timeout=10)

    alert._evaluation_checkpoint_loop = loop_stub
    original_wired = alert._evaluation_checkpoint_wired

    def slow_wired():
        # Hold every scheduler in the pre-lock checks together so
        # they all contend for creation at the same moment.
        threading.Event().wait(timeout=0.05)
        return original_wired()

    alert._evaluation_checkpoint_wired = slow_wired
    schedulers = [threading.Thread(
        target=alert._schedule_evaluation_checkpoint_flush)
        for _ in range(16)]
    for scheduler in schedulers:
        scheduler.start()
    for scheduler in schedulers:
        scheduler.join(timeout=10)
    try:
        assert len(created) == 1
        assert alert.__dict__["_evaluation_checkpoint_thread"] \
            is created[0]
        assert created[0].is_alive()
    finally:
        release.set()
        alert.stop()
    assert not created[0].is_alive()


def test_schedule_racing_stop_creates_no_thread_after_stop(factory):
    # A scheduler that passed its _stopping/wired checks while
    # stop() ran must not create the thread after stop() joined
    # and returned: its commit() would race the caller's teardown
    # close().  The in-lock _stopping re-check refuses it.
    alert = _wired_alert(factory)
    alert.__dict__.update({"_bg_loop": None, "_bg_thread": None,
                           "streamer": None})
    entered = threading.Event()
    proceed = threading.Event()
    original_wired = alert._evaluation_checkpoint_wired

    def blocking_wired():
        entered.set()
        proceed.wait(timeout=10)
        return original_wired()

    alert._evaluation_checkpoint_wired = blocking_wired
    scheduler = threading.Thread(
        target=alert._schedule_evaluation_checkpoint_flush)
    scheduler.start()
    assert entered.wait(timeout=10)
    alert.stop()  # joins nothing: no thread created yet
    proceed.set()
    scheduler.join(timeout=10)
    assert not scheduler.is_alive()
    thread = alert.__dict__.get("_evaluation_checkpoint_thread")
    assert thread is None or not thread.is_alive()


def test_busy_checkpoint_thread_join_timeout_declared_degraded(
        factory):
    # Reviewer 20342: a checkpoint thread busy past the bounded
    # join must not read as a clean stop and leases must not be
    # released silently under it.  The stop is declared
    # degraded/incomplete (return value, flags, named errors,
    # owner diagnostics), the lease stays held in the database,
    # and a later stop() after the thread exits completes and
    # releases it.
    import time as _time
    alert = _wired_alert(factory)
    alert.__dict__.update({
        "_bg_loop": None, "_bg_thread": None, "streamer": None,
        "_stop_drain_timeout_seconds": 0.2,
        "active_triggers": {}, "_degraded_symbols": set(),
        "_symbol_queues": {}, "_symbol_last_tick": {},
        "_last_tick_at": None,
    })
    session = factory()
    grant = WorkerLeaseStore().acquire(
        session, KEY, alert._lease_owner_id())
    session.commit()
    session.close()
    alert._worker_lease_grants["BTCUSDT:Futures"] = grant
    entered = threading.Event()
    release = threading.Event()

    def busy_loop():
        entered.set()
        release.wait(timeout=10)

    alert._evaluation_checkpoint_loop = busy_loop
    alert._schedule_evaluation_checkpoint_flush()
    assert entered.wait(timeout=10)
    thread = alert.__dict__["_evaluation_checkpoint_thread"]
    try:
        started = _time.monotonic()
        assert alert.stop() is False
        assert _time.monotonic() - started < 5  # bounded join
        assert thread.is_alive()
        assert alert.__dict__["_stop_degraded"] is True
        assert alert.__dict__["_stop_complete"] is False
        assert alert.__dict__[
            "_stop_lease_release_refused"] is True
        errors = alert.__dict__["_stop_drain_errors"]
        assert "stop_checkpoint_thread_join_timeout" in errors
        assert "stop_degraded_checkpoint_thread_alive" in errors
        assert ("stop_lease_release_refused_"
                "checkpoint_thread_alive") in errors
        # No silent lease release: grant retained, DB lease still
        # active under the same owner/generation.
        assert alert._worker_lease_grants[
            "BTCUSDT:Futures"] is grant
        session = factory()
        lease = WorkerLeaseStore().get(session, KEY)
        assert lease.state == "active"
        assert lease.owner_id == grant.owner_id
        assert lease.generation == grant.generation
        session.close()
        # Declared on the owner diagnostics face, not only logs.
        face = alert.feed_diagnostics()
        assert face["stop_degraded"] is True
        assert face["stop_complete"] is False
        assert face["stop_lease_release_refused"] is True
        assert face["checkpoint_thread_alive"] is True
    finally:
        release.set()
    thread.join(timeout=10)
    assert not thread.is_alive()
    # Recovery: a later stop() joins the exited thread, releases
    # the lease and completes -- the degraded stop is not a
    # permanent false state.
    assert alert.stop() is True
    assert alert.__dict__["_stop_degraded"] is False
    assert alert.__dict__["_stop_complete"] is True
    assert alert.__dict__["_stop_lease_release_refused"] is False
    assert "BTCUSDT:Futures" not in alert._worker_lease_grants
    session = factory()
    lease = WorkerLeaseStore().get(session, KEY)
    assert lease.state == "evacuated"
    session.close()


def test_stop_busy_checkpoint_join_timeout_refuses_false_completion(
        factory, monkeypatch):
    # Reviewer 20342: a checkpoint thread stuck inside its flush
    # past the bounded join must not be ignored -- stop() used to
    # release leases and return as if stopped while the stuck
    # thread could still commit afterwards. Now the join timeout
    # is a declared incomplete stop: False returned, degradation
    # named, leases NOT released under the stuck thread; a retry
    # after it exits joins, releases and completes.
    alert = _wired_alert(factory)
    alert.__dict__.update({
        "_stop_drain_timeout_seconds": 0.2,
        "_bg_loop": None,
        "_bg_thread": None,
        "streamer": None,
    })
    assert asyncio.run(
        alert._ensure_tick_generation("BTCUSDT:Futures")) is True
    _quiesce_checkpoint_thread(alert)  # grants kept, thread stopped
    assert "BTCUSDT:Futures" in alert._worker_lease_grants
    session = factory()
    try:
        assert session.query(PathLease).one().state == "active"
    finally:
        session.close()

    entered = threading.Event()
    release_flush = threading.Event()
    committed_after_stop = []

    def busy_flush(*_args, **_kwargs):
        entered.set()
        assert release_flush.wait(timeout=10)
        committed_after_stop.append(True)  # the late commit
        return {}

    monkeypatch.setattr(
        alert, "_flush_evaluation_checkpoints", busy_flush)
    alert._schedule_evaluation_checkpoint_flush()
    thread = alert.__dict__["_evaluation_checkpoint_thread"]
    assert entered.wait(timeout=5)
    try:
        assert alert.stop() is False
        assert thread.is_alive()  # still stuck inside the flush
        assert "stop_checkpoint_thread_join_timeout" in \
            alert.__dict__.get("_stop_drain_errors", [])
        assert alert.__dict__["_stop_checkpoint_thread_stuck"] is True
        # Leases were not released under the stuck thread: the
        # grant is still held and the durable lease still active,
        # so no next owner is invited in under a predecessor that
        # may still commit.
        assert "BTCUSDT:Futures" in alert._worker_lease_grants
        assert alert._evaluation_checkpoint_outcomes.get(
            "BTCUSDT:Futures") != "lease_released"
        session = factory()
        try:
            assert session.query(PathLease).one().state == "active"
        finally:
            session.close()
    finally:
        release_flush.set()
    # The stuck flush lands after the incomplete stop returned --
    # exactly the race that must stay declared, never hidden.
    thread.join(timeout=5)
    assert committed_after_stop == [True]
    assert not thread.is_alive()
    # Retry completes honestly: joins the exited thread, releases
    # the lease, clears the stuck declaration.
    assert alert.stop() is True
    assert alert.__dict__["_stop_checkpoint_thread_stuck"] is False
    assert "BTCUSDT:Futures" not in alert._worker_lease_grants
    session = factory()
    try:
        assert session.query(PathLease).one().state == "evacuated"
    finally:
        session.close()


def test_idle_lease_not_released_after_stop_began_mid_flush(
        factory, monkeypatch):
    # Reviewer 20361: the checkpoint loop ran renew -> flush ->
    # release-idle with no _stopping re-check between steps.  For
    # an idle symbol (no live worker, nothing buffered, frontier
    # flushed) a flush blocked past stop()'s bounded join would,
    # once unblocked, fall through to release-idle and release
    # the DB lease even though stop had already begun and been
    # declared degraded/incomplete -- inviting the next owner in
    # before any retry stop() joined the thread.  The loop must
    # re-check _stopping between steps: after the flush unblocks
    # and the thread exits, the lease is still active in the DB
    # until the retry stop() releases it.
    alert = _wired_alert(factory)
    alert.__dict__.update({
        "_stop_drain_timeout_seconds": 0.2,
        "_bg_loop": None,
        "_bg_thread": None,
        "streamer": None,
        "_symbol_workers": {},  # idle: release-idle would take it
    })
    session = factory()
    grant = WorkerLeaseStore().acquire(
        session, KEY, alert._lease_owner_id())
    session.commit()
    session.close()
    alert._worker_lease_grants["BTCUSDT:Futures"] = grant

    entered = threading.Event()
    release_flush = threading.Event()

    def busy_flush(*_args, **_kwargs):
        entered.set()
        assert release_flush.wait(timeout=10)
        return {}

    monkeypatch.setattr(
        alert, "_flush_evaluation_checkpoints", busy_flush)
    alert._schedule_evaluation_checkpoint_flush()
    thread = alert.__dict__["_evaluation_checkpoint_thread"]
    assert entered.wait(timeout=5)
    try:
        assert alert.stop() is False  # join timeout, degraded
        assert thread.is_alive()  # still stuck inside the flush
    finally:
        release_flush.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    # Before any retry stop(): the thread exited without running
    # release-idle past the begun stop -- grant retained and the
    # durable lease still active under the same owner/generation.
    assert alert._worker_lease_grants["BTCUSDT:Futures"] is grant
    assert alert._evaluation_checkpoint_outcomes.get(
        "BTCUSDT:Futures") != "lease_released"
    session = factory()
    try:
        lease = WorkerLeaseStore().get(session, KEY)
        assert lease.state == "active"
        assert lease.owner_id == grant.owner_id
        assert lease.generation == grant.generation
    finally:
        session.close()
    # The retry stop() is what releases it, and completes.
    assert alert.stop() is True
    assert "BTCUSDT:Futures" not in alert._worker_lease_grants
    session = factory()
    try:
        assert session.query(PathLease).one().state == "evacuated"
    finally:
        session.close()


def test_owner_face_names_stuck_checkpoint_thread_stop():
    from capitalguard.application.services.owner_operations import (
        feed_diagnosis_lines)
    lines = feed_diagnosis_lines({
        "stop_drain_errors": ["stop_checkpoint_thread_join_timeout"],
        "stop_checkpoint_thread_stuck": True})
    assert any("إيقاف غير مكتمل" in line for line in lines), lines
    lines = feed_diagnosis_lines({
        "stop_drain_errors": [],
        "stop_checkpoint_thread_stuck": False})
    assert not any("إيقاف غير مكتمل" in line for line in lines), lines
