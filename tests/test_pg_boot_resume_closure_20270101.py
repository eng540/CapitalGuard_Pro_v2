"""PostgreSQL boot-resume closure acceptance (2027-01-01).

Real PostgreSQL only: large settled history, trusted-horizon
second boot without event-log rescan, composite index plan,
tamper after the horizon, statement/lock timeout naming, and
repeated boot with no repeat.  Guarded like the other destructive
PG suites: loopback cg_test* database plus cluster id match;
CG_BOOT_PG_REQUIRE=1 turns a missing guard into a failure (CI).
"""
from __future__ import annotations

import os
import time
from urllib.parse import urlparse

import pytest
from sqlalchemy import create_engine, event, insert, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.boot_resume_wiring import (
    run_boot_progress_resume)
from capitalguard.application.services.evaluation_checkpoint import (
    CheckpointKey)
from capitalguard.application.services.event_log_shadow import (
    anchor_fingerprint)
from capitalguard.application.services.progress_checkpoints import (
    ProgressCheckpointStore, ProgressPoint)
from capitalguard.application.services.progress_resumer import (
    discover_progress_scopes)
from capitalguard.domain.market_event import MarketEvent, batch_fingerprint
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
    EvaluationCheckpoint, EvaluationIntervalDeposit, EvaluationResult)
from capitalguard.infrastructure.db.models.event_log import (
    MarketEventBatchHead, MarketEventLog, MarketEventLogAnchor)
from capitalguard.infrastructure.db.models.path_lease import PathLease
from capitalguard.infrastructure.db.models.progress_checkpoint import (
    EvidenceManifest, MarketEventReceipt, PathProgressCheckpoint)
from capitalguard.infrastructure.observability.swallow import sqlstate_of

BTC = CheckpointKey("binance", "Futures", "BTCUSDT")
TABLES = [EvaluationCheckpoint.__table__,
          EvaluationIntervalDeposit.__table__,
          EvaluationResult.__table__, MarketEventLog.__table__,
          MarketEventBatchHead.__table__,
          MarketEventLogAnchor.__table__,
          PathProgressCheckpoint.__table__,
          MarketEventReceipt.__table__, EvidenceManifest.__table__,
          PathLease.__table__]
HEADS = 20000


@pytest.fixture()
def pg_factory():
    url = os.environ.get("CG_TEST_PG_URL", "")
    require = os.environ.get("CG_BOOT_PG_REQUIRE") == "1"
    parsed = urlparse(url.replace("postgresql+psycopg2://",
                                  "postgresql://"))
    ok = parsed.hostname in ("127.0.0.1", "localhost") and \
        parsed.path.lstrip("/").startswith("cg_test")
    if not ok:
        if require:
            pytest.fail("CG_TEST_PG_URL must name a loopback cg_test* "
                        "database for boot-resume PG acceptance")
        pytest.skip("no disposable loopback cg_test* PostgreSQL")
    engine = create_engine(url)
    with engine.connect() as conn:
        cluster = str(conn.execute(text(
            "SELECT system_identifier FROM pg_control_system()"
        )).scalar())
    if cluster != os.environ.get("CG_TEST_PG_CLUSTER_ID", ""):
        engine.dispose()
        if require:
            pytest.fail("CG_TEST_PG_CLUSTER_ID does not match the "
                        "disposable cluster")
        pytest.skip("CG_TEST_PG_CLUSTER_ID mismatch; refusing")
    Base.metadata.drop_all(engine, tables=TABLES)
    Base.metadata.create_all(engine, tables=TABLES)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    yield engine, factory
    Base.metadata.drop_all(engine, tables=TABLES)
    engine.dispose()


def _seed_large(engine, heads=HEADS):
    events, head_rows = [], []
    prev = ""
    for seq in range(1, heads + 1):
        ev = MarketEvent(
            venue="binance", market="Futures", symbol="BTCUSDT",
            agg_id=seq, price="100", qty="1", event_time_ms=1000,
            receive_time_ms=1000, source="live")
        fp = ev.fingerprint()
        head_fp = batch_fingerprint(
            scope=BTC.scope, batch_seq=seq, id_min=seq, id_max=seq,
            event_fingerprints=[fp], prev_fingerprint=prev)
        events.append(dict(
            venue="binance", market="Futures", symbol="BTCUSDT",
            agg_id=seq, price="100", qty="1", event_time_ms=1000,
            receive_time_ms=1000, sources="live", fingerprint=fp,
            batch_seq=seq, position=0))
        head_rows.append(dict(
            venue="binance", market="Futures", symbol="BTCUSDT",
            batch_seq=seq, id_min=seq, id_max=seq, event_count=1,
            fingerprint=head_fp, prev_fingerprint=prev))
        prev = head_fp
    with engine.begin() as conn:
        for i in range(0, heads, 2000):
            conn.execute(insert(MarketEventLog), events[i:i + 2000])
            conn.execute(insert(MarketEventBatchHead),
                         head_rows[i:i + 2000])
        conn.execute(insert(MarketEventLogAnchor), [dict(
            venue="binance", market="Futures", symbol="BTCUSDT",
            anchored_batch_seq=heads,
            anchored_head_fingerprint=prev, anchored_id_max=heads,
            anchored_event_total=heads,
            anchor_fingerprint=anchor_fingerprint(
                BTC.scope, batch_seq=heads, head_fingerprint=prev,
                id_max=heads, event_total=heads,
                prev_anchor_fingerprint=""),
            prev_anchor_fingerprint="")])
        conn.execute(text("ANALYZE market_event_log"))
        conn.execute(text("ANALYZE market_event_batch_head"))
    return prev


def test_pg_large_history_trusted_second_boot(pg_factory):
    engine, factory = pg_factory
    _seed_large(engine)
    started = time.monotonic()
    reports = run_boot_progress_resume(factory)
    first = time.monotonic() - started
    report = reports[BTC.scope]
    assert report.snapshot.bound(ProgressPoint.PERSISTED) == HEADS
    assert report.snapshot.bound(ProgressPoint.RECEIVED) == HEADS

    statements = []

    @event.listens_for(engine, "before_cursor_execute")
    def _count(conn, cursor, statement, parameters, context,
               executemany):
        statements.append((statement.lower(), parameters))

    try:
        started = time.monotonic()
        reports2 = run_boot_progress_resume(factory)
        second = time.monotonic() - started
    finally:
        event.remove(engine, "before_cursor_execute", _count)
    assert reports2[BTC.scope].snapshot.bound(
        ProgressPoint.PERSISTED) == HEADS
    # Settled history is not rescanned: no event-log row reads and
    # no distinct discovery scan on the trusted second boot.
    event_reads = [(s, p) for s, p in statements
                   if "from market_event_log " in s or "from market_event_log\n" in s]
    # The only event-log read allowed on a trusted repeat boot is
    # the single first unevaluated batch (named boot_evaluator
    # stop); settled batches are never rescanned.
    assert len(event_reads) <= 1, event_reads
    for stmt, _params in event_reads:
        assert "batch_seq =" in stmt, stmt
    assert not any("distinct" in s for s, _p in statements)
    assert second < first
    # No repeat: receipts/deposits unchanged across boots.
    session = factory()
    try:
        assert session.query(MarketEventReceipt).count() == HEADS
        assert session.query(EvaluationIntervalDeposit).count() == 0
        progress = session.query(PathProgressCheckpoint).filter_by(
            symbol="BTCUSDT", point="persisted").one()
        assert progress.verified_batch_seq == HEADS
        assert progress.verified_head_fingerprint
    finally:
        session.close()
    assert discover_progress_scopes(factory) == (BTC,)


def test_pg_composite_index_plan_and_tamper_after_horizon(pg_factory):
    engine, factory = pg_factory
    _seed_large(engine, heads=3000)
    with engine.connect() as conn:
        plan = "\n".join(str(row[0]) for row in conn.execute(text(
            "EXPLAIN SELECT agg_id FROM market_event_log "
            "WHERE venue='binance' AND market='Futures' "
            "AND symbol='BTCUSDT' AND batch_seq=2999 "
            "ORDER BY position")))
    assert "ix_market_event_log_scope_batch_position" in plan, plan
    reports = run_boot_progress_resume(factory)
    assert reports[BTC.scope].snapshot.bound(
        ProgressPoint.PERSISTED) == 3000
    # Corrupt the tail head fingerprint (DDL bypass of the
    # append-only trigger, the declared threat-model limit):
    # anchor/horizon must name it.
    with engine.begin() as conn:
        conn.execute(text(
            "ALTER TABLE market_event_batch_head "
            "DISABLE TRIGGER trg_market_event_head_immutable"))
        conn.execute(text(
            "UPDATE market_event_batch_head SET fingerprint=:fp "
            "WHERE symbol='BTCUSDT' AND batch_seq=3000"),
            {"fp": "0" * 64})
        conn.execute(text(
            "ALTER TABLE market_event_batch_head "
            "ENABLE TRIGGER trg_market_event_head_immutable"))
    store = ProgressCheckpointStore()
    session = factory()
    try:
        problems = store.verify_chain_and_anchor(session, BTC)
    finally:
        session.close()
    assert problems, "tampered tail must block named"


def test_pg_lock_timeout_names_sqlstate(pg_factory):
    engine, factory = pg_factory
    _seed_large(engine, heads=10)
    blocker = engine.connect()
    trans = blocker.begin()
    blocker.execute(text(
        "LOCK TABLE market_event_batch_head IN ACCESS EXCLUSIVE MODE"))
    session = factory()
    try:
        session.execute(text("SET LOCAL lock_timeout = '300ms'"))
        session.execute(text("SET LOCAL statement_timeout = '2s'"))
        with pytest.raises(OperationalError) as caught:
            ProgressCheckpointStore().verify_chain_context(session, BTC)
        assert sqlstate_of(caught.value) in ("55P03", "57014")
    finally:
        session.rollback()
        session.close()
        trans.rollback()
        blocker.close()


def test_pg_ambiguous_commit_retry_no_duplicate(pg_factory):
    """Commit lands, response is lost (OperationalError): the
    bounded per-scope retry observes durable progress/receipts and
    repeats nothing."""
    from sqlalchemy.exc import OperationalError as SAOperationalError

    from capitalguard.application.services.boot_resume_wiring import (
        resume_scopes_with_lease)
    from capitalguard.application.services.progress_resumer import (
        BootProgressResumer)
    engine, factory = pg_factory
    _seed_large(engine, heads=50)
    real = BootProgressResumer(factory)

    class Ambiguous:
        calls = 0

        def resume_scope(self, key, *, generation=None,
                         frontier_agg_id=None):
            Ambiguous.calls += 1
            report = real.resume_scope(
                key, generation=generation,
                frontier_agg_id=frontier_agg_id)
            if Ambiguous.calls == 1:
                raise SAOperationalError(
                    "commit", None, Exception("connection lost"))
            return report

    reports = resume_scopes_with_lease(
        factory, Ambiguous(), [BTC], retry_delays=(0, 0))
    assert Ambiguous.calls == 2
    assert reports[BTC.scope].snapshot.bound(
        ProgressPoint.PERSISTED) == 50
    session = factory()
    try:
        assert session.query(MarketEventReceipt).count() == 50
        assert session.query(EvaluationIntervalDeposit).count() == 0
    finally:
        session.close()


def test_pg_disconnect_during_verification_named(pg_factory):
    """Backend terminated mid-verification: named OperationalError
    with SQLSTATE, nothing consumed."""
    import threading

    engine, factory = pg_factory
    _seed_large(engine, heads=10)
    blocker = engine.connect()
    trans = blocker.begin()
    blocker.execute(text(
        "LOCK TABLE market_event_batch_head IN ACCESS EXCLUSIVE MODE"))
    session = factory()
    pid = session.execute(text("SELECT pg_backend_pid()")).scalar()
    session.commit()

    def terminate():
        time.sleep(0.3)
        with engine.connect() as conn:
            conn.execute(text(
                "SELECT pg_terminate_backend(:pid)"), {"pid": pid})
            conn.commit()

    threading.Thread(target=terminate, daemon=True).start()
    try:
        session.execute(text("SET LOCAL lock_timeout = '10s'"))
        with pytest.raises(OperationalError) as caught:
            ProgressCheckpointStore().verify_chain_context(session, BTC)
        # A terminated backend may carry no client SQLSTATE;
        # the named type is the bound, never guessed text.
        assert sqlstate_of(caught.value) in (
            None, "57P01", "08006", "08003", "55P03", "57014")
    finally:
        try:
            session.rollback()
        except Exception:
            pass
        session.close()
        trans.rollback()
        blocker.close()


def test_pg_corrupt_new_batch_after_horizon_blocks(pg_factory):
    engine, factory = pg_factory
    _seed_large(engine, heads=20)
    reports = run_boot_progress_resume(factory)
    assert reports[BTC.scope].snapshot.bound(
        ProgressPoint.PERSISTED) == 20
    # New batch lands after the trusted horizon with a tampered row.
    with engine.begin() as conn:
        prev = conn.execute(text(
            "SELECT fingerprint FROM market_event_batch_head "
            "WHERE symbol='BTCUSDT' AND batch_seq=20")).scalar()
        ev = MarketEvent(
            venue="binance", market="Futures", symbol="BTCUSDT",
            agg_id=21, price="100", qty="1", event_time_ms=1000,
            receive_time_ms=1000, source="live")
        head_fp = batch_fingerprint(
            scope=BTC.scope, batch_seq=21, id_min=21, id_max=21,
            event_fingerprints=[ev.fingerprint()],
            prev_fingerprint=prev)
        conn.execute(insert(MarketEventLog), [dict(
            venue="binance", market="Futures", symbol="BTCUSDT",
            agg_id=21, price="999", qty="1", event_time_ms=1000,
            receive_time_ms=1000, sources="live",
            fingerprint=ev.fingerprint(), batch_seq=21, position=0)])
        conn.execute(insert(MarketEventBatchHead), [dict(
            venue="binance", market="Futures", symbol="BTCUSDT",
            batch_seq=21, id_min=21, id_max=21, event_count=1,
            fingerprint=head_fp, prev_fingerprint=prev)])
        old_afp = conn.execute(text(
            "SELECT anchor_fingerprint FROM market_event_log_anchor "
            "WHERE symbol='BTCUSDT'")).scalar()
        conn.execute(text(
            "UPDATE market_event_log_anchor SET "
            "anchored_batch_seq=21, anchored_head_fingerprint=:fp, "
            "anchored_id_max=21, anchored_event_total=21, "
            "anchor_fingerprint=:afp, prev_anchor_fingerprint=:pafp "
            "WHERE symbol='BTCUSDT'"),
            {"fp": head_fp, "pafp": old_afp,
             "afp": anchor_fingerprint(
                BTC.scope, batch_seq=21, head_fingerprint=head_fp,
                id_max=21, event_total=21,
                prev_anchor_fingerprint=old_afp)})
    session = factory()
    try:
        problems = ProgressCheckpointStore().verify_chain_and_anchor(
            session, BTC)
    finally:
        session.close()
    assert any("event_tampered:21" in p for p in problems), problems


def test_pg_keyset_and_page_index_plans(pg_factory):
    engine, factory = pg_factory
    _seed_large(engine, heads=3000)
    with engine.begin() as conn:
        conn.execute(insert(EvaluationIntervalDeposit), [dict(
            venue="binance", market="Futures", symbol="BTCUSDT",
            interval_start_agg_id=i, interval_end_agg_id=i,
            batch_seq=i, interval_fingerprint="f" * 64, generation=1,
            result_count=0) for i in range(1, 3001)])
        conn.execute(insert(EvidenceManifest), [dict(
            venue="binance", market="Futures", symbol="BTCUSDT",
            interval_start_agg_id=i, interval_end_agg_id=i,
            object_key=f"obj-{i}", object_fingerprint="f" * 64,
            object_size=1, status="COMMITTED")
            for i in range(1, 3001)])
        conn.execute(text("ANALYZE evaluation_interval_deposits"))
        conn.execute(text("ANALYZE evidence_manifests"))
        conn.execute(text("ANALYZE path_progress_checkpoints"))
    queries = {
        "uq_market_event_batch_head": (
            "EXPLAIN SELECT venue, market, symbol "
            "FROM market_event_batch_head WHERE "
            "(venue, market, symbol) > ('binance','Futures','BTCUSDT') "
            "ORDER BY venue, market, symbol LIMIT 1"),
        "ix_evaluation_deposit_scope_start": (
            "EXPLAIN SELECT interval_start_agg_id "
            "FROM evaluation_interval_deposits WHERE venue='binance' "
            "AND market='Futures' AND symbol='BTCUSDT' "
            "AND interval_start_agg_id > 2990 "
            "ORDER BY interval_start_agg_id LIMIT 250"),
        "ix_evidence_manifest_scope_id": (
            "EXPLAIN SELECT id FROM evidence_manifests "
            "WHERE venue='binance' AND market='Futures' "
            "AND symbol='BTCUSDT' AND id > 2990 ORDER BY id LIMIT 250"),
    }
    with engine.connect() as conn:
        for index_name, query in queries.items():
            plan = "\n".join(str(r[0]) for r in conn.execute(text(query)))
            assert "Seq Scan" not in plan, (index_name, plan)
            assert "Index" in plan, (index_name, plan)


def test_pg_disconnect_during_commit_retry_no_duplicate(pg_factory):
    """Backend terminated as COMMIT is issued: client outcome is
    unknown; bounded retry reconciles from durable state and
    duplicates nothing either way the commit landed."""
    from capitalguard.application.services.boot_resume_wiring import (
        resume_scopes_with_lease)
    from capitalguard.application.services.progress_resumer import (
        BootProgressResumer)
    engine, factory = pg_factory
    _seed_large(engine, heads=30)
    real = BootProgressResumer(factory)

    class KillOnCommit:
        calls = 0

        def resume_scope(self, key, *, generation=None,
                         frontier_agg_id=None):
            KillOnCommit.calls += 1
            if KillOnCommit.calls > 1:
                return real.resume_scope(
                    key, generation=generation,
                    frontier_agg_id=frontier_agg_id)
            session = factory()
            pid = session.execute(
                text("SELECT pg_backend_pid()")).scalar()
            session.execute(text(
                "INSERT INTO market_event_receipts "
                "(venue, market, symbol, agg_id, first_agg_id, "
                "fingerprint, source, receive_time_ms, created_at) VALUES "
                "('binance','Futures','BTCUSDT',1,1,:fp,"
                "'legacy_log_reconcile',1000,now()) "
                "ON CONFLICT DO NOTHING"), {"fp": "a" * 64})
            with engine.connect() as conn:
                conn.execute(text(
                    "SELECT pg_terminate_backend(:pid)"),
                    {"pid": pid})
                conn.commit()
            try:
                session.commit()
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()
            raise OperationalError(
                "commit", None, Exception("outcome unknown"))

    reports = resume_scopes_with_lease(
        factory, KillOnCommit(), [BTC], retry_delays=(0, 0))
    assert KillOnCommit.calls >= 2, reports[BTC.scope].blockers
    assert reports[BTC.scope].snapshot.bound(
        ProgressPoint.PERSISTED) == 30
    session = factory()
    try:
        assert session.query(MarketEventReceipt).count() == 30
    finally:
        session.close()


def test_pg_ambiguous_lease_acquire_recovers_generation(pg_factory):
    from capitalguard.application.services.boot_resume_wiring import (
        resume_scopes_with_lease)
    from capitalguard.application.services.progress_resumer import (
        BootProgressResumer)
    from capitalguard.application.services.worker_lease import (
        WorkerLeaseStore)
    engine, factory = pg_factory
    _seed_large(engine, heads=10)
    session = factory()
    grant = WorkerLeaseStore().acquire(session, BTC, "boot-owner-pg")
    session.commit()
    session.close()
    reports = resume_scopes_with_lease(
        factory, BootProgressResumer(factory), [BTC],
        lease_owner_id="boot-owner-pg", retry_delays=(0,))
    assert reports[BTC.scope].generation > grant.generation
    assert reports[BTC.scope].snapshot.bound(
        ProgressPoint.PERSISTED) == 10
    assert not any(b.startswith("lease_held")
                   for b in reports[BTC.scope].blockers)


def test_pg_settled_payload_immutable_under_horizon(pg_factory):
    engine, factory = pg_factory
    _seed_large(engine, heads=10)
    reports = run_boot_progress_resume(factory)
    assert reports[BTC.scope].snapshot.bound(
        ProgressPoint.PERSISTED) == 10
    with engine.connect() as conn:
        with pytest.raises(Exception) as caught:
            conn.execute(text(
                "UPDATE market_event_log SET price='999' "
                "WHERE symbol='BTCUSDT' AND agg_id=1"))
            conn.commit()
        assert "market_event_log_payload_immutable" in str(caught.value)
        conn.rollback()
        with pytest.raises(Exception) as caught:
            conn.execute(text(
                "DELETE FROM market_event_log "
                "WHERE symbol='BTCUSDT' AND agg_id=1"))
            conn.commit()
        assert "market_event_log_append_only" in str(caught.value)
        conn.rollback()
        # Duplicate-source merge remains the one allowed update.
        conn.execute(text(
            "UPDATE market_event_log SET sources='live+backfill' "
            "WHERE symbol='BTCUSDT' AND agg_id=1"))
        conn.commit()


def test_pg_event_log_truncate_and_sources_monotonic(pg_factory):
    engine, factory = pg_factory
    _seed_large(engine, heads=3)
    with engine.connect() as conn:
        with pytest.raises(Exception):
            conn.execute(text("TRUNCATE market_event_log"))
            conn.commit()
        conn.rollback()
        with pytest.raises(Exception) as caught:
            conn.execute(text(
                "UPDATE market_event_log SET sources='evil' "
                "WHERE symbol='BTCUSDT' AND agg_id=1"))
            conn.commit()
        assert "sources_not_monotonic" in str(caught.value)
        conn.rollback()


def test_pg_intermediate_head_and_anchor_immutable(pg_factory):
    engine, factory = pg_factory
    _seed_large(engine, heads=10)
    run_boot_progress_resume(factory)
    with engine.connect() as conn:
        for stmt in (
                "UPDATE market_event_batch_head SET event_count=99 "
                "WHERE symbol='BTCUSDT' AND batch_seq=5",
                "DELETE FROM market_event_batch_head "
                "WHERE symbol='BTCUSDT' AND batch_seq=5",
                "TRUNCATE market_event_batch_head",
                "DELETE FROM market_event_log_anchor "
                "WHERE symbol='BTCUSDT'",
                "UPDATE market_event_log_anchor "
                "SET anchored_event_total=0 WHERE symbol='BTCUSDT'"):
            with pytest.raises(Exception):
                conn.execute(text(stmt))
                conn.commit()
            conn.rollback()


def test_pg_lease_commit_then_response_lost_recovers(pg_factory):
    """Commit actually lands, then the client raises as if the
    response was lost; retry releases own lease and
    re-acquires a fresh generation."""
    from capitalguard.application.services.boot_resume_wiring import (
        resume_scopes_with_lease)
    from capitalguard.application.services.progress_resumer import (
        BootProgressResumer)
    engine, factory = pg_factory
    _seed_large(engine, heads=10)
    state = {"raised": False}

    def flaky_factory():
        session = factory()
        if not state["raised"]:
            real_commit = session.commit

            def commit_then_raise():
                real_commit()
                state["raised"] = True
                raise OperationalError(
                    "commit", None, Exception("response lost"))

            session.commit = commit_then_raise
        return session

    reports = resume_scopes_with_lease(
        flaky_factory, BootProgressResumer(factory), [BTC],
        lease_owner_id="boot-owner-commit-lost", retry_delays=(0, 0))
    assert state["raised"]
    assert reports[BTC.scope].snapshot.bound(
        ProgressPoint.PERSISTED) == 10
    assert not any(b.startswith("lease_held")
                   for b in reports[BTC.scope].blockers)


def test_pg_insert_into_sealed_batch_blocked(pg_factory):
    engine, factory = pg_factory
    _seed_large(engine, heads=5)
    run_boot_progress_resume(factory)
    with engine.connect() as conn:
        with pytest.raises(Exception) as caught:
            conn.execute(text(
                "INSERT INTO market_event_log (venue, market, symbol,"
                " agg_id, price, qty, event_time_ms, receive_time_ms,"
                " sources, sequence_state, window_n, fingerprint,"
                " batch_seq, position) VALUES ('binance','Futures',"
                "'BTCUSDT',999,'100','1',1000,1000,'live','point',1,"
                ":fp,3,99)"), {"fp": "b" * 64})
            conn.commit()
        assert "insert_into_sealed_batch" in str(caught.value)
        conn.rollback()
        with pytest.raises(Exception) as caught:
            conn.execute(text(
                "UPDATE market_event_log_anchor "
                "SET prev_anchor_fingerprint=:fp "
                "WHERE symbol='BTCUSDT'"), {"fp": "c" * 64})
            conn.commit()
        assert "anchor_not_monotonic" in str(caught.value)
        conn.rollback()


def test_pg_resume_commit_then_response_lost_no_duplicate(pg_factory):
    """resume_scope's own reconcile COMMIT lands, response lost;
    wiring retry observes durable state, duplicates nothing."""
    from capitalguard.application.services.boot_resume_wiring import (
        resume_scopes_with_lease)
    from capitalguard.application.services.progress_resumer import (
        BootProgressResumer)
    engine, factory = pg_factory
    _seed_large(engine, heads=20)
    state = {"commits": 0}

    def flaky_factory():
        session = factory()
        real_commit = session.commit

        def commit_then_maybe_raise():
            real_commit()
            state["commits"] += 1
            # 1st commit = lease acquire; 2nd = resume reconcile.
            if state["commits"] == 2:
                raise OperationalError(
                    "commit", None, Exception("response lost"))

        session.commit = commit_then_maybe_raise
        return session

    reports = resume_scopes_with_lease(
        flaky_factory, BootProgressResumer(flaky_factory), [BTC],
        retry_delays=(0, 0))
    assert reports[BTC.scope].snapshot.bound(
        ProgressPoint.PERSISTED) == 20
    session = factory()
    try:
        assert session.query(MarketEventReceipt).count() == 20
    finally:
        session.close()


def test_pg_late_refill_anchor_id_max_running_max(pg_factory):
    from capitalguard.application.services.event_log_shadow import (
        upsert_tail_anchor)
    engine, factory = pg_factory
    session = factory()
    upsert_tail_anchor(session, BTC.scope, batch_seq=1,
                       head_fingerprint="a" * 64, id_max=3,
                       event_count=3)
    session.commit()
    upsert_tail_anchor(session, BTC.scope, batch_seq=2,
                       head_fingerprint="b" * 64, id_max=5,
                       event_count=1)
    session.commit()
    # Late refill [4] in seq3: id_max regresses per batch, anchor
    # keeps cumulative max 5 and the trigger accepts it.
    upsert_tail_anchor(session, BTC.scope, batch_seq=3,
                       head_fingerprint="c" * 64, id_max=4,
                       event_count=1)
    session.commit()
    row = session.query(MarketEventLogAnchor).one()
    assert row.anchored_batch_seq == 3
    assert row.anchored_id_max == 5
    assert row.anchored_event_total == 5
    session.close()


def test_pg_writer_late_refill_keeps_anchor_running_max(pg_factory):
    from capitalguard.application.services.event_log_shadow import (
        EventLogShadowWriter, event_from_payload)
    engine, factory = pg_factory

    def ticks(ids, replay=False):
        return [event_from_payload(
            {"symbol": "BTCUSDT", "market": "Futures",
             "price": 49735.0, "venue_ts": 1798670000000 + i,
             "agg_id": i, "replay": replay},
            market="Futures", receive_time_ms=1) for i in ids]

    writer = EventLogShadowWriter(factory, enabled=True)
    writer.write_events(ticks([1, 2, 3]))
    writer.write_events(ticks([5]))
    writer.write_events(ticks([4], replay=True))
    session = factory()
    try:
        anchor = session.query(MarketEventLogAnchor).one()
        assert anchor.anchored_batch_seq == 3
        assert anchor.anchored_id_max == 5
        assert anchor.anchored_event_total == 5
        assert [h.id_max for h in session.query(
            MarketEventBatchHead).order_by(
                MarketEventBatchHead.batch_seq)] == [3, 5, 4]
    finally:
        session.close()
