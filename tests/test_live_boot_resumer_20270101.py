"""Live boot wiring of the progress resumer (2027-01-01).

Gap proven on main 60adcb87: ``BootProgressResumer`` had no
production caller -- only its own module and tests referenced it, so
a Core restart never reconciled the five progress points.  These
tests pin the wired behaviour: startup discovers scopes from the
durable tables, reconciles each to its last contiguous proven bound
with no loss and no repeat across restarts, names every failure per
scope without stopping healthy scopes or startup, and never
deposits a verified-but-unevaluated interval as evaluated (that
evaluation belongs to the alert owner; the blocker names it).
"""
import hashlib
import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.evaluation_checkpoint import (
    CheckpointKey, EvaluationCheckpointStore, stage_result_rows)
from capitalguard.application.services.event_log_shadow import (
    upsert_tail_anchor)
from capitalguard.application.services.progress_checkpoints import (
    ProgressCheckpointStore, ProgressPoint)
from capitalguard.application.services.boot_resume_wiring import (
    run_boot_progress_resume)
from capitalguard.application.services.progress_resumer import (
    boot_resume_summary, discover_progress_scopes)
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
ETH = CheckpointKey("binance", "Futures", "ETHUSDT")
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
    """Fresh engine+factory on the same file = a restarted process."""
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


def boot(db_path):
    """One Core boot: new engine, run the wired entry, dispose."""
    engine, factory = factory_for(db_path)
    try:
        return run_boot_progress_resume(factory)
    finally:
        engine.dispose()


def bound(report, point):
    return report.snapshot.bound(point)


def test_boot_discovers_scopes_and_reconciles_bounds_without_inventing_evaluation(db_path):
    seed(db_path, [(BTC, 1, 10, 1), (BTC, 11, 20, 2), (ETH, 1, 5, 1)])
    engine, factory = factory_for(db_path)
    try:
        assert discover_progress_scopes(factory) == (BTC, ETH)
    finally:
        engine.dispose()

    reports = boot(db_path)
    btc, eth = reports[BTC.scope], reports[ETH.scope]
    # Received/Persisted reconciled from the verified log at boot.
    assert bound(btc, ProgressPoint.RECEIVED) == 20
    assert bound(btc, ProgressPoint.PERSISTED) == 20
    assert bound(eth, ProgressPoint.PERSISTED) == 5
    # Nothing was evaluated, so no evaluated bound is invented: the
    # verified interval stops named for the alert evaluation owner.
    assert bound(btc, ProgressPoint.EVALUATED) is None
    assert any(b.startswith("boot_evaluator_unavailable:1-")
               and b.endswith(":owner=alert_evaluation")
               for b in btc.blockers), btc.blockers
    assert btc.evaluated_intervals == ()

    # Second boot (restart): same bounds, same named stop, and no
    # duplicated receipts or deposits -- no loss, no repeat.
    reports2 = boot(db_path)
    btc2 = reports2[BTC.scope]
    assert bound(btc2, ProgressPoint.RECEIVED) == 20
    assert bound(btc2, ProgressPoint.PERSISTED) == 20
    assert bound(btc2, ProgressPoint.EVALUATED) is None
    engine, factory = factory_for(db_path)
    session = factory()
    try:
        assert session.query(MarketEventReceipt).count() == 3
        assert session.query(EvaluationIntervalDeposit).count() == 0
    finally:
        session.close()
        engine.dispose()


def test_boot_resumes_after_committed_evaluation_and_proves_no_transition_financial(db_path):
    seed(db_path, [(BTC, 1, 10, 1)])
    # Pre-crash process: interval evaluated and deposited for real
    # through the existing checkpoint contract.
    engine, factory = factory_for(db_path)
    session = factory()
    store = EvaluationCheckpointStore()
    generation = store.acquire(session, BTC)
    session.commit()
    fingerprint = store.verified_interval_fingerprint(
        session, BTC, start=1, end=10, batch_seq=1)

    def result_writer(sess):
        rows = stage_result_rows(
            sess, BTC, agg_start=1, agg_end=10,
            transitions=[{"transition_key": "evaluated:1-10",
                          "subject_type": "interval",
                          "action": "evaluated"}],
            generation=generation)
        for row in rows:
            row.checkpoint_batch_seq = 1
        sess.flush()
        return len(rows), hashlib.sha256(
            ",".join(r.fingerprint for r in rows).encode()).hexdigest()

    result = store.advance_with_deposit(
        session, BTC, interval_start_agg_id=1, interval_end_agg_id=10,
        batch_seq=1, interval_fingerprint=fingerprint,
        generation=generation, result_writer=result_writer)
    assert result.outcome.value == "advanced"
    session.commit()
    session.close()
    engine.dispose()

    reports = boot(db_path)
    btc = reports[BTC.scope]
    assert bound(btc, ProgressPoint.EVALUATED) == 10
    # Financially committed is never assumed from the deposit: it
    # advances here only because the existing evaluated action row
    # proves no transition for the interval (integration provider).
    assert bound(btc, ProgressPoint.FINANCIALLY_COMMITTED) == 10
    assert not any(b.startswith("financial_proof_pending:")
                   for b in btc.blockers), btc.blockers
    assert not any(b.startswith("boot_evaluator_unavailable")
                   for b in btc.blockers)

    # Restart again: evaluated work is not repeated or lost.
    reports2 = boot(db_path)
    assert bound(reports2[BTC.scope], ProgressPoint.EVALUATED) == 10
    engine, factory = factory_for(db_path)
    session = factory()
    try:
        assert session.query(EvaluationIntervalDeposit).count() == 1
    finally:
        session.close()
        engine.dispose()


def test_one_broken_scope_does_not_stop_healthy_scope(db_path):
    seed(db_path, [(BTC, 1, 10, 1), (ETH, 1, 5, 1)])
    # Tamper BTC's tail: delete its anchor row.
    engine, factory = factory_for(db_path)
    session = factory()
    session.query(MarketEventLogAnchor).filter_by(
        symbol="BTCUSDT").delete()
    session.commit()
    session.close()
    engine.dispose()

    reports = boot(db_path)
    assert reports[BTC.scope].blockers, "broken scope must stop named"
    assert bound(reports[ETH.scope], ProgressPoint.PERSISTED) == 5

    summary = boot_resume_summary(reports)
    json.dumps(summary)  # owner summary is JSON-safe
    eth = summary["binance:Futures:ETHUSDT"]
    assert eth["bounds"]["persisted"] == 5
    # Unknown is None, never zero.
    assert eth["bounds"]["evidence_complete"] is None


def test_startup_wiring_runs_resume_before_market_observers(db_path, monkeypatch):
    seed(db_path, [(ETH, 1, 5, 1)])
    from capitalguard.interfaces.api import main as api
    from capitalguard.infrastructure.db import uow

    engine, factory = factory_for(db_path)
    monkeypatch.setattr(uow, "_session_factory", factory)
    try:
        api._run_boot_progress_resume()
    finally:
        engine.dispose()
    state = api.app.state.boot_progress_resume
    assert state["status"] == "completed"
    assert state["scopes"]["binance:Futures:ETHUSDT"]["bounds"][
        "persisted"] == 5

    # A resume failure is named in owner state and never raises into
    # startup: healthy symbols still start.
    def broken_factory():
        raise RuntimeError("db down")

    monkeypatch.setattr(uow, "_session_factory", broken_factory)
    # No retry delays in the test: a database that stays down ends
    # named failed after the bounded attempts (2027-01-01 incident
    # repair), with the SQLSTATE slot present for diagnosis.
    monkeypatch.setattr(api, "BOOT_RESUME_RETRY_DELAYS_SECONDS", ())
    api._run_boot_progress_resume()
    assert api.app.state.boot_progress_resume == {
        "status": "failed", "error": "RuntimeError",
        "sqlstate": None, "attempts": 1}

    # Ordering in the real startup sequence: resume starts before
    # the market observers (alert evaluation) and the finisher
    # awaits it before starting them, so the resumer generation
    # never fences a live tick -- but on_startup itself must not
    # await the whole-chain verify, or uvicorn serves nothing
    # (not even /live) until it finishes and the deploy times
    # out in a restart loop (93fdefbe on Hostless, 2027-01-01).
    source = Path(api.__file__).read_text()
    startup = source[source.index("async def on_startup"):]
    assert "await asyncio.to_thread(_run_boot_progress_resume)" \
        not in startup
    assert startup.index("boot_resume_task = asyncio.create_task") \
        < startup.index("_finish_boot_after_resume(")
    finisher = source[source.index(
        "async def _finish_boot_after_resume"):]
    assert finisher.index("await resume_task") < finisher.index(
        "_start_market_observers")


def test_finish_boot_waits_for_resume_then_marks_ready(monkeypatch):
    """Live evaluation and ready wait for resume; liveness does
    not.  While resume is pending the finisher must not start
    observers/outbox nor mark ready."""
    import asyncio

    from capitalguard.interfaces.api import main as api

    order = []

    async def scenario():
        gate = asyncio.Event()

        async def resume():
            await gate.wait()
            api.app.state.boot_progress_resume = {
                "status": "completed", "scopes": {}}
            order.append("resume")

        async def fake_observers(alert_service, native_spot):
            order.append("observers")

        class Outbox:
            async def start(self):
                order.append("outbox")

        monkeypatch.setattr(api, "_start_market_observers",
                            fake_observers)
        api.app.state.ready = False
        api.app.state.runtime_status = "starting"
        resume_task = asyncio.create_task(resume())
        finisher = asyncio.create_task(api._finish_boot_after_resume(
            resume_task, object(), None, Outbox()))
        await asyncio.sleep(0.05)
        # Port/liveness path is free (startup handler returned);
        # nothing live has started and ready is still false.
        assert order == []
        assert api.app.state.ready is False
        assert api.liveness_check()["runtime_status"] == "starting"
        gate.set()
        await finisher
        assert order == ["resume", "observers", "outbox"]
        assert api.app.state.ready is True
        assert api.app.state.runtime_status == "ready"

    asyncio.run(scenario())


def test_boot_resume_verifies_chain_once_per_scope(db_path, monkeypatch):
    """resume_scope verified the whole chain, then sync_persisted
    re-verified it: double full scan per scope at boot.  The
    verified horizon must be passed through."""
    seed(db_path, [(ETH, 1, 5, 1), (ETH, 6, 9, 2)])
    engine, factory = factory_for(db_path)
    calls = []
    original = ProgressCheckpointStore.verify_chain_context

    def counting(self, session, key):
        calls.append(key.scope)
        return original(self, session, key)

    monkeypatch.setattr(ProgressCheckpointStore,
                        "verify_chain_context", counting)
    try:
        reports = run_boot_progress_resume(factory)
    finally:
        engine.dispose()
    assert bound(reports[ETH.scope], ProgressPoint.PERSISTED) == 9
    assert calls == [ETH.scope]


def test_boot_resume_on_postgresql(tmp_path):
    """Real PostgreSQL: boot discovery + reconcile + named stop,
    then a second boot with no repeat (generation fencing included)."""
    pgserver = pytest.importorskip("pgserver")
    server = pgserver.get_server(str(tmp_path / "pgdata"))
    try:
        engine = create_engine(server.get_uri())
        Base.metadata.create_all(engine, tables=TABLES)
        factory = sessionmaker(bind=engine, expire_on_commit=False)
        session = factory()
        ensure_batch(session, BTC, 1, 10, 1)
        ensure_batch(session, ETH, 1, 5, 1)
        session.commit()
        session.close()

        reports = run_boot_progress_resume(factory)
        assert bound(reports[BTC.scope], ProgressPoint.PERSISTED) == 10
        assert bound(reports[ETH.scope], ProgressPoint.PERSISTED) == 5
        assert any(b.startswith("boot_evaluator_unavailable:1-")
                   for b in reports[BTC.scope].blockers)

        reports2 = run_boot_progress_resume(factory)
        assert bound(reports2[BTC.scope], ProgressPoint.PERSISTED) == 10
        session = factory()
        try:
            assert session.query(MarketEventReceipt).count() == 2
            assert session.query(
                EvaluationIntervalDeposit).count() == 0
        finally:
            session.close()
        engine.dispose()
    finally:
        server.cleanup()


def test_finish_boot_top_level_resume_failure_stays_not_ready(monkeypatch):
    """A top-level resume failure must not start live evaluation
    or declare ready: bounds were never reconciled.  Named
    per-scope blockers inside a completed resume are separate."""
    import asyncio

    from capitalguard.interfaces.api import main as api

    order = []

    async def scenario():
        async def resume():
            api.app.state.boot_progress_resume = {
                "status": "failed", "error": "RuntimeError"}

        async def fake_observers(alert_service, native_spot):
            order.append("observers")

        class Outbox:
            async def start(self):
                order.append("outbox")

        monkeypatch.setattr(api, "_start_market_observers",
                            fake_observers)
        api.app.state.ready = False
        api.app.state.runtime_status = "starting"
        resume_task = asyncio.create_task(resume())
        await api._finish_boot_after_resume(
            resume_task, object(), None, Outbox())
        assert order == []
        assert api.app.state.ready is False
        assert api.app.state.runtime_status == "boot_resume_failed"
        assert api.liveness_check()["runtime_status"] == \
            "boot_resume_failed"

    asyncio.run(scenario())


def test_boot_no_evaluator_verifies_first_interval_only(db_path):
    """Live boot has no synchronous evaluator and stops named at
    the first verified interval.  It must not verify every
    unevaluated batch in the scope first (per-head remote round
    trips kept fdd7b230 in ``starting`` until restart, 2027-01-01),
    while whole-chain verify + persisted fold still complete."""
    seed(db_path, [(BTC, i * 10 + 1, i * 10 + 10, i + 1)
                   for i in range(30)])
    progress = []
    engine, factory = factory_for(db_path)
    try:
        reports = run_boot_progress_resume(
            factory,
            progress_callback=lambda done, total, scope:
                progress.append((done, total, scope)))
    finally:
        engine.dispose()
    btc = reports[BTC.scope]
    assert bound(btc, ProgressPoint.PERSISTED) == 300
    assert any(b.startswith("boot_evaluator_unavailable:1-10:")
               for b in btc.blockers), btc.blockers
    assert progress[0] == (0, None, BTC.scope)  # streamed scopes: total unknown
    assert progress[-1] == (1, None, None)

    # The plan itself: bounded walk returns the first verified
    # interval only; the unbounded walk still returns all.
    engine, factory = factory_for(db_path)
    session = factory()
    try:
        store = EvaluationCheckpointStore()
        limited = store.verified_recovery_plan(
            session, BTC, max_intervals=1)
        assert [(i.start_agg_id, i.end_agg_id)
                for i in limited.intervals] == [(1, 10)]
        full = store.verified_recovery_plan(session, BTC)
        assert len(full.intervals) == 30
        assert full.intervals[-1].end_agg_id == 300
    finally:
        session.close()
        engine.dispose()
