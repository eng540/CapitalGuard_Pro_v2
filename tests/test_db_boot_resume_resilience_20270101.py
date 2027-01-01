"""Boot-resume database resilience (incident 2027-01-01).

One transient database failure during a restart storm became a
permanent ``boot_resume_failed``: no retry, the SQLSTATE hidden
behind a bare exception type, scope discovery scanning the whole
batch-head table, and Alembic connecting without the bounded waits
every other boot path has.  These tests pin the four repairs.
"""
from __future__ import annotations

import logging

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services import owner_controls
from capitalguard.application.services.progress_resumer import (
    discover_progress_scopes)
from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
    EvaluationCheckpoint)
from capitalguard.infrastructure.db.models.event_log import (
    MarketEventBatchHead)
from capitalguard.infrastructure.db.models.progress_checkpoint import (
    PathProgressCheckpoint)
from capitalguard.infrastructure.observability.swallow import sqlstate_of


class _Orig(Exception):
    def __init__(self, pgcode):
        super().__init__("connection detail that must never be logged")
        self.pgcode = pgcode


def _operational(pgcode):
    return OperationalError("SELECT 1", {}, _Orig(pgcode))


def test_sqlstate_of_names_the_layer_without_exception_text():
    assert sqlstate_of(_operational("57014")) == "57014"
    assert sqlstate_of(_operational("55P03")) == "55P03"
    wrapped = RuntimeError("outer")
    wrapped.__cause__ = _operational("08006")
    assert sqlstate_of(wrapped) == "08006"
    assert sqlstate_of(RuntimeError("plain")) is None
    assert sqlstate_of(_operational("not-a-code")) is None


def _factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/boot.db")
    for model in (MarketEventBatchHead, PathProgressCheckpoint,
                  EvaluationCheckpoint):
        model.__table__.create(engine)
    return engine, sessionmaker(bind=engine)


def test_discover_scopes_skip_scans_batch_heads(tmp_path):
    engine, factory = _factory(tmp_path)
    session = factory()
    try:
        # Many heads per scope: discovery cost must follow the
        # scope count, not the head count.
        for symbol in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
            for seq in range(1, 60):
                session.add(MarketEventBatchHead(
                    venue="binance", market="futures", symbol=symbol,
                    batch_seq=seq, id_min=seq, id_max=seq,
                    event_count=1, fingerprint="f" * 64))
        # A scope known only from progress rows is still resumed.
        session.add(PathProgressCheckpoint(
            venue="binance", market="spot", symbol="XRPUSDT",
            point="received", fingerprint=""))
        session.commit()
    finally:
        session.close()

    head_queries = []

    @event.listens_for(engine, "before_cursor_execute")
    def _count(conn, cursor, statement, parameters, context,
               executemany):
        if "market_event_batch_head" in statement:
            head_queries.append(statement)

    try:
        scopes = discover_progress_scopes(factory)
    finally:
        event.remove(engine, "before_cursor_execute", _count)
        engine.dispose()
    assert [key.scope for key in scopes] == [
        ("binance", "Futures", "BTCUSDT"),
        ("binance", "Futures", "ETHUSDT"),
        ("binance", "Futures", "SOLUSDT"),
        ("binance", "Spot", "XRPUSDT"),
    ]
    # One index seek per batch-head scope plus the empty probe --
    # never a distinct scan over every head.
    assert len(head_queries) == 4
    assert all("DISTINCT" not in q.upper() for q in head_queries)


def test_boot_resume_retries_transient_database_failure(monkeypatch):
    from capitalguard.application.services import boot_resume_wiring
    from capitalguard.interfaces.api import main as api

    calls = {"n": 0}

    def flaky(session_factory, progress_callback=None):
        calls["n"] += 1
        if calls["n"] < 3:
            raise _operational("57014")
        return {}

    monkeypatch.setattr(
        boot_resume_wiring, "run_boot_progress_resume", flaky)
    monkeypatch.setattr(
        api, "BOOT_RESUME_RETRY_DELAYS_SECONDS", (0, 0))
    api._run_boot_progress_resume()
    assert calls["n"] == 3
    assert api.app.state.boot_progress_resume["status"] == "completed"
    assert api.app.state.boot_progress_resume["attempts"] == 3


def test_boot_resume_still_fails_named_when_database_stays_down(
        monkeypatch):
    from capitalguard.application.services import boot_resume_wiring
    from capitalguard.interfaces.api import main as api

    def down(session_factory, progress_callback=None):
        raise _operational("08006")

    monkeypatch.setattr(
        boot_resume_wiring, "run_boot_progress_resume", down)
    monkeypatch.setattr(
        api, "BOOT_RESUME_RETRY_DELAYS_SECONDS", (0,))
    api._run_boot_progress_resume()
    state = api.app.state.boot_progress_resume
    assert state["status"] == "failed"
    assert state["attempts"] == 2
    assert state["sqlstate"] == "08006"


def test_schema_revision_failure_logs_sqlstate_not_text(caplog):
    class _Session:
        def execute(self, *_args):
            raise _operational("57014")

        def rollback(self):
            pass

    with caplog.at_level(logging.ERROR):
        with pytest.raises(owner_controls.SchemaRevisionUnreadable):
            owner_controls._db_revision(_Session())
    assert "57014" in caplog.text
    assert "must never be logged" not in caplog.text


def _seed_batches(factory, symbol="BTCUSDT", count=5):
    from capitalguard.application.services.event_log_shadow import (
        upsert_tail_anchor)
    from capitalguard.domain.market_event import (
        MarketEvent, batch_fingerprint)
    from capitalguard.infrastructure.db.models.event_log import (
        MarketEventLog, MarketEventLogAnchor)
    from capitalguard.infrastructure.db.models.progress_checkpoint import (
        EvidenceManifest, MarketEventReceipt)
    engine = factory.kw["bind"] if hasattr(factory, "kw") else None
    session = factory()
    prev = ""
    for seq in range(1, count + 1):
        event = MarketEvent(
            venue="binance", market="Futures", symbol=symbol,
            agg_id=seq, price="100", qty="1", event_time_ms=1000,
            receive_time_ms=1000, source="live")
        session.add(MarketEventLog(
            venue="binance", market="Futures", symbol=symbol,
            agg_id=seq, price="100", qty="1", event_time_ms=1000,
            receive_time_ms=1000, sources="live",
            fingerprint=event.fingerprint(), batch_seq=seq,
            position=0))
        head_fp = batch_fingerprint(
            scope=("binance", "Futures", symbol), batch_seq=seq,
            id_min=seq, id_max=seq,
            event_fingerprints=[event.fingerprint()],
            prev_fingerprint=prev)
        session.add(MarketEventBatchHead(
            venue="binance", market="Futures", symbol=symbol,
            batch_seq=seq, id_min=seq, id_max=seq, event_count=1,
            fingerprint=head_fp, prev_fingerprint=prev))
        session.flush()
        upsert_tail_anchor(
            session, ("binance", "Futures", symbol), batch_seq=seq,
            head_fingerprint=head_fp, id_max=seq, event_count=1)
        prev = head_fp
    session.commit()
    session.close()
    return prev


def _full_factory(tmp_path):
    from capitalguard.infrastructure.db.models.base import Base
    from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
        EvaluationCheckpoint, EvaluationIntervalDeposit,
        EvaluationResult)
    from capitalguard.infrastructure.db.models.event_log import (
        MarketEventLog, MarketEventLogAnchor)
    from capitalguard.infrastructure.db.models.path_lease import PathLease
    from capitalguard.infrastructure.db.models.progress_checkpoint import (
        EvidenceManifest, MarketEventReceipt)
    engine = create_engine(f"sqlite:///{tmp_path}/full.db")
    Base.metadata.create_all(engine, tables=[
        EvaluationCheckpoint.__table__,
        EvaluationIntervalDeposit.__table__,
        EvaluationResult.__table__, MarketEventLog.__table__,
        MarketEventBatchHead.__table__,
        MarketEventLogAnchor.__table__,
        PathProgressCheckpoint.__table__,
        MarketEventReceipt.__table__, EvidenceManifest.__table__,
        PathLease.__table__])
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


def test_trusted_horizon_skips_settled_history_but_not_new(tmp_path):
    from capitalguard.application.services.evaluation_checkpoint import (
        CheckpointKey)
    from capitalguard.application.services.progress_checkpoints import (
        ProgressCheckpointStore)
    from capitalguard.infrastructure.db.models.event_log import (
        MarketEventLog)
    engine, factory = _full_factory(tmp_path)
    _seed_batches(factory, count=5)
    key = CheckpointKey("binance", "Futures", "BTCUSDT")
    store = ProgressCheckpointStore()
    session = factory()
    context = store.verify_chain_context(session, key, page_size=2)
    assert context.problems == ()
    assert context.trusted_through_batch_seq is None
    store.reconcile_legacy_receipts(session, key)
    _state, problems = store.sync_persisted(
        session, key, verified_context=context)
    assert problems == ()
    session.commit()
    # Tamper settled history: boot must not rescan it (background
    # chain verification owns that audit), horizon binds the head.
    row = session.query(MarketEventLog).filter_by(
        batch_seq=1).one()
    row.price = "999"
    session.commit()
    context2 = store.verify_chain_context(session, key, page_size=2)
    assert context2.trusted_through_batch_seq == 5
    assert context2.problems == ()
    session.close()
    # A new batch after the horizon verifies in full: tamper it.
    _seed_batches(factory, symbol="ETHUSDT", count=1)
    session = factory()
    eth = CheckpointKey("binance", "Futures", "ETHUSDT")
    row = session.query(MarketEventLog).filter_by(
        symbol="ETHUSDT").one()
    row.price = "999"
    session.commit()
    problems = store.verify_chain_and_anchor(session, eth)
    assert any("event_tampered" in p for p in problems)
    # Tampered horizon itself is named, never trusted.
    progress = session.query(PathProgressCheckpoint).filter_by(
        symbol="BTCUSDT", point="persisted").one()
    progress.verified_head_fingerprint = "0" * 64
    session.commit()
    problems = store.verify_chain_and_anchor(session, key)
    assert "verified_horizon_tampered" in problems
    session.close()
    engine.dispose()


def test_per_scope_transient_retry_and_sanitized_blocker(tmp_path):
    from capitalguard.application.services.boot_resume_wiring import (
        resume_scopes_with_lease)
    from capitalguard.application.services.evaluation_checkpoint import (
        CheckpointKey)
    from capitalguard.application.services.progress_resumer import (
        ResumeReport)
    engine, factory = _full_factory(tmp_path)
    key = CheckpointKey("binance", "Futures", "BTCUSDT")

    class Flaky:
        calls = 0

        def resume_scope(self, key, *, generation=None,
                         frontier_agg_id=None):
            Flaky.calls += 1
            if Flaky.calls < 3:
                raise _operational("08006")
            return ResumeReport(key, generation, (), (), (), (), (), None)

    reports = resume_scopes_with_lease(
        factory, Flaky(), [key], retry_delays=(0, 0))
    assert Flaky.calls == 3
    assert reports[key.scope].blockers == ()

    class Down:
        def resume_scope(self, key, *, generation=None,
                         frontier_agg_id=None):
            raise _operational("57014")

    reports = resume_scopes_with_lease(
        factory, Down(), [key], retry_delays=(0,))
    blocker = reports[key.scope].blockers[0]
    assert blocker == "resume_failed:OperationalError:57014"
    assert "must never be logged" not in blocker
    engine.dispose()


def test_sqlalchemy_pool_timeout_is_transient_and_retried(tmp_path):
    from sqlalchemy.exc import TimeoutError as SATimeoutError

    from capitalguard.application.services.boot_resume_wiring import (
        _transient_db_failure, resume_scopes_with_lease)
    from capitalguard.application.services.evaluation_checkpoint import (
        CheckpointKey)
    from capitalguard.application.services.progress_resumer import (
        ResumeReport)
    assert _transient_db_failure(SATimeoutError("pool timeout"))
    engine, factory = _full_factory(tmp_path)
    key = CheckpointKey("binance", "Futures", "BTCUSDT")

    class Flaky:
        calls = 0

        def resume_scope(self, key, *, generation=None,
                         frontier_agg_id=None):
            Flaky.calls += 1
            if Flaky.calls == 1:
                raise SATimeoutError("pool timeout sentinel")
            return ResumeReport(key, generation, (), (), (), (), (), None)

    reports = resume_scopes_with_lease(
        factory, Flaky(), [key], retry_delays=(0,))
    assert Flaky.calls == 2
    assert reports[key.scope].blockers == ()
    engine.dispose()


def test_safe_blocker_never_leaks_exception_text():
    from capitalguard.application.services.progress_resumer import (
        _safe_blocker, fatal_boot_blockers, ResumeReport)
    from capitalguard.application.services.evaluation_checkpoint import (
        CheckpointKey)
    assert _safe_blocker(ValueError(
        "ordering:evaluated>persisted:5>3")) == \
        "ordering:evaluated>persisted:5>3"
    assert _safe_blocker(ValueError(
        "host=db.internal password=sentinel")) == "ValueError"
    key = CheckpointKey("binance", "Futures", "BTCUSDT")
    fatal = ResumeReport(key, 1, (), (), (), (),
                         ("event_tampered:3:9",), None)
    benign = ResumeReport(key, 1, (), (), (), (),
                          ("boot_evaluator_unavailable:1-9",), None)
    assert fatal_boot_blockers({key.scope: fatal})
    assert not fatal_boot_blockers({key.scope: benign})


def test_safe_blocker_allowlist_rejects_credential_shape():
    from capitalguard.application.services.progress_resumer import (
        _safe_blocker)
    assert _safe_blocker(ValueError("db_password:abc123")) == "ValueError"
    assert _safe_blocker(ValueError(
        "ordering:evaluated>persisted:5>3")) == \
        "ordering:evaluated>persisted:5>3"


def test_ambiguous_lease_acquire_recovers_fresh_generation(tmp_path):
    """Acquire commit landed, response lost: retry with the same
    boot owner releases its own lease and re-acquires a fresh
    generation instead of reporting its own lease as foreign."""
    from capitalguard.application.services.boot_resume_wiring import (
        resume_scopes_with_lease)
    from capitalguard.application.services.evaluation_checkpoint import (
        CheckpointKey)
    from capitalguard.application.services.progress_resumer import (
        ResumeReport)
    from capitalguard.application.services.worker_lease import (
        WorkerLeaseStore)
    engine, factory = _full_factory(tmp_path)
    key = CheckpointKey("binance", "Futures", "BTCUSDT")
    session = factory()
    grant = WorkerLeaseStore().acquire(session, key, "boot-owner-1")
    session.commit()
    session.close()
    seen = {}

    class Fake:
        def resume_scope(self, key, *, generation=None,
                         frontier_agg_id=None):
            seen["generation"] = generation
            return ResumeReport(key, generation, (), (), (), (), (), None)

    reports = resume_scopes_with_lease(
        factory, Fake(), [key], lease_owner_id="boot-owner-1",
        retry_delays=(0,))
    assert seen["generation"] > grant.generation
    assert reports[key.scope].blockers == ()
    engine.dispose()


def test_foreign_lease_owner_report_not_polluted(tmp_path):
    from capitalguard.application.services.boot_resume_wiring import (
        resume_scopes_with_lease)
    from capitalguard.application.services.evaluation_checkpoint import (
        CheckpointKey)
    from capitalguard.application.services.worker_lease import (
        WorkerLeaseStore)
    engine, factory = _full_factory(tmp_path)
    key = CheckpointKey("binance", "Futures", "BTCUSDT")
    session = factory()
    WorkerLeaseStore().acquire(session, key, "foreign-owner")
    session.commit()
    session.close()

    class Fake:
        def resume_scope(self, *a, **k):
            raise AssertionError("must not resume foreign lease")

    reports = resume_scopes_with_lease(
        factory, Fake(), [key], lease_owner_id="boot-owner-2",
        retry_delays=(0,))
    blockers = reports[key.scope].blockers
    assert len(blockers) == 1
    assert blockers[0].startswith("lease_held_by_live_owner:")
    assert "foreign-owner" not in blockers[0]
    engine.dispose()


def test_own_lease_release_commit_failure_closes_session(tmp_path):
    from capitalguard.application.services.boot_resume_wiring import (
        resume_scopes_with_lease)
    from capitalguard.application.services.evaluation_checkpoint import (
        CheckpointKey)
    from capitalguard.application.services.worker_lease import (
        WorkerLeaseStore)
    from sqlalchemy.exc import OperationalError as SAOperationalError
    engine, factory = _full_factory(tmp_path)
    key = CheckpointKey("binance", "Futures", "BTCUSDT")
    session = factory()
    WorkerLeaseStore().acquire(session, key, "boot-owner-3")
    session.commit()
    session.close()
    closed = {"count": 0}

    def flaky_factory():
        s = factory()
        real_commit = s.commit
        real_close = s.close

        def commit_then_raise():
            real_commit()
            raise SAOperationalError(
                "commit", None, Exception("response lost"))

        def close_counted():
            closed["count"] += 1
            real_close()

        s.commit = commit_then_raise
        s.close = close_counted
        return s

    class Fake:
        def resume_scope(self, *a, **k):
            raise AssertionError("must not resume")

    reports = resume_scopes_with_lease(
        flaky_factory, Fake(), [key], lease_owner_id="boot-owner-3",
        retry_delays=())
    assert closed["count"] >= 1
    assert reports[key.scope].blockers[0].startswith("resume_failed:")
    engine.dispose()


def test_lease_rollback_failure_closes_session(tmp_path):
    from capitalguard.application.services.boot_resume_wiring import (
        resume_scopes_with_lease)
    from capitalguard.application.services.evaluation_checkpoint import (
        CheckpointKey)
    from capitalguard.application.services.worker_lease import (
        WorkerLeaseStore)
    engine, factory = _full_factory(tmp_path)
    key = CheckpointKey("binance", "Futures", "BTCUSDT")
    session = factory()
    WorkerLeaseStore().acquire(session, key, "foreign-2")
    session.commit()
    session.close()
    closed = {"count": 0}

    def flaky_factory():
        s = factory()
        real_close = s.close

        def rollback_raise():
            raise RuntimeError("rollback failed")

        def close_counted():
            closed["count"] += 1
            real_close()

        s.rollback = rollback_raise
        s.close = close_counted
        return s

    class Fake:
        def resume_scope(self, *a, **k):
            raise AssertionError("must not resume")

    reports = resume_scopes_with_lease(
        flaky_factory, Fake(), [key], lease_owner_id="boot-owner-4",
        retry_delays=())
    assert closed["count"] >= 1
    assert reports[key.scope].blockers[0].startswith("resume_failed:")
    engine.dispose()
