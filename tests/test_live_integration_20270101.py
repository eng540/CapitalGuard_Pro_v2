"""Live integration of the three architecture heads (2027-01-01).

Pins the reviewer blockers and the activation boundaries wired on
the integration head: lease generation actually passed to the
boot resumer, absent evidence probe never orphans, gap-sink
failure retries, alert wiring order (sink before streamer start),
real providers, and the default-off evaluation flag.
"""
import inspect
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
    ProgressCheckpointStore, ProgressPoint)
from capitalguard.application.services.progress_resumer import (
    BootProgressResumer, existing_financial_proof_provider)
from capitalguard.application.services.worker_lease import (
    WorkerLeaseStore)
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


def test_resume_all_passes_lease_generation_and_releases(factory):
    resumer = BootProgressResumer(factory, lease_owner_id="boot:test")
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
    reports = resumer.resume_all([KEY])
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


def test_resume_all_never_fences_live_owner(factory):
    session = factory()
    grant = WorkerLeaseStore().acquire(session, KEY, "alert:live")
    session.commit()
    session.close()
    resumer = BootProgressResumer(factory, lease_owner_id="boot:test")
    reports = resumer.resume_all([KEY])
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


def test_snapshots_carry_levels_but_no_unproven_flags():
    alert = _bare_alert()
    gap = SimpleNamespace(market="futures", symbol="BTCUSDT")
    snapshots = alert._selective_snapshots_for(gap)
    assert len(snapshots) == 1
    snap = snapshots[0]
    assert [str(i.level) for i in snap.influencers] == [
        "100", "90", "110", "120"]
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
