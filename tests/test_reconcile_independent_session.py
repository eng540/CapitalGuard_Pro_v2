"""Regression: the post-commit stop verification read must not tear down the CALLER's unit of work.

Defect seen live (private paper, 2026-11-30): AlertService.reconcile_stop_from_db read through session_scope(). In the
same asyncio task that call shares the caller's task-scoped session and its finally block removes it from the registry,
so the recommendation the caller just committed became detached. _to_entity then hit DetachedInstanceError, returned
None, and _commit_and_dispatch silently skipped notify_card_update: no UPDATE outbox row, stale channel card.

These tests use the REAL task-scoped registry, the REAL session_scope, the REAL reconcile, the REAL _to_entity and the
REAL outbox service on the SQLite test DB. Nothing patches session_scope. Offline; this is not live-runtime proof."""
import asyncio
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session, close_all_sessions, scoped_session, sessionmaker

from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.infrastructure.db import uow
from capitalguard.infrastructure.db.models import (
    Base,
    PublicationDelivery,
    PublishedMessage,
    Recommendation,
    RecommendationEvent,
    RecommendationStatusEnum,
)
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

pytestmark = pytest.mark.asyncio

CHANNEL = -1001234567890


def _delete_all_rows(db_engine):
    with db_engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())


@pytest.fixture()
def registry(db_engine, monkeypatch):
    factory = sessionmaker(bind=db_engine, expire_on_commit=False)
    reg = scoped_session(factory, scopefunc=uow._session_scope_key)
    monkeypatch.setattr(uow, "SessionScoped", reg)
    monkeypatch.setattr(uow, "_session_factory", factory)
    # Start empty, not only end empty: the session-scoped DB is shared by the
    # whole pytest process and pytest-randomly shuffles order, so a due
    # PublicationDelivery (or pending notice intent) committed by an earlier
    # test that never cleaned up is picked up by this test's global
    # process_due_once() scan (CI #8293: assert 1 == 0 in
    # test_channel_reply_failure_logs_durable_safe_state, green on the same
    # tree in #8292). No close_all_sessions() here: setup is mid-test for
    # any fixture created before this one.
    _delete_all_rows(db_engine)
    yield reg
    _close_all_scopes(reg)
    reg.remove()
    # These tests COMMIT on the session-scoped test DB; leave it empty for tests that assume a clean database.
    _delete_all_rows(db_engine)


def _close_all_scopes(reg):
    """Teardown hardening (the pool-timeout teardown class): sessions leaked into OTHER task scopes keep their
    pool connections checked out past the test; reg.remove() only clears THIS scope, so the row cleanup could
    wait out the 30s QueuePool checkout. close_all_sessions() is the SQLAlchemy 2.0 successor of the deprecated
    scoped_session.close_all(): it closes every session this process's factories still hold (leaked scoped
    sessions and independent reads alike), returning their connections. Process-wide rather than per-registry:
    fine in test teardown, never to be called mid-test."""
    close_all_sessions()


def _make_rec(session, telegram_id):
    user = UserRepository(session).find_or_create(telegram_id=telegram_id, first_name="A")
    rec = Recommendation(
        analyst_id=user.id, asset="BTCUSDT", side="LONG", entry=Decimal("60165"), stop_loss=Decimal("59565"),
        targets=[{"price": "60950", "close_percent": 100}], status=RecommendationStatusEnum.ACTIVE, market="Futures",
    )
    session.add(rec)
    session.commit()
    session.add(PublishedMessage(recommendation_id=rec.id, telegram_channel_id=CHANNEL, telegram_message_id=20))
    session.commit()
    session.refresh(rec)
    return rec


def _service(repo, outbox=None):
    svc = AlertService(MagicMock(), MagicMock(), repo, MagicMock())
    svc.schedule_rebuild_index = lambda: True
    life = LifecycleService(repo=repo, notifier=MagicMock(), outbox_service=outbox)
    life.alert_service = svc
    return svc, life


async def test_reconcile_leaves_the_callers_session_and_objects_attached(registry):
    s = registry()
    rec = _make_rec(s, 7801)
    repo = RecommendationRepository()
    svc, _ = _service(repo)
    svc.active_triggers = {"BTCUSDT:Futures": [{"id": rec.id, "item_type": "recommendation", "stop_loss": Decimal("59565")}]}

    verdict = svc.reconcile_stop_from_db("recommendation", rec.id)

    assert verdict in ("ok", "not_in_index")
    assert registry.registry.has(), "the caller's registered session must not be removed"
    assert registry() is s
    assert rec in s, "the caller's committed object must stay attached"
    assert repo._to_entity(rec) is not None, "lazy loads on the caller's object must still work"


async def test_commit_and_dispatch_enqueues_the_card_update_row_with_a_real_registry(registry):
    s = registry()
    repo = RecommendationRepository()
    outbox = PublicationOutboxService(repo, MagicMock())
    rec = _make_rec(s, 7802)
    svc, life = _service(repo, outbox)
    svc.active_triggers = {"BTCUSDT:Futures": [{"id": rec.id, "item_type": "recommendation", "stop_loss": Decimal("59565")}]}

    rec.stop_loss = Decimal("59700")
    s.add(RecommendationEvent(recommendation_id=rec.id, event_type="SL_UPDATED", event_data={"new": "59700.0", "mode": "MANUAL"}))
    ok = await life._commit_and_dispatch(s, rec, rebuild_alerts=True, post_commit_notify_nonfatal=True)

    assert ok is True
    assert s.info.get("cg_card_update_failed") is None
    event_id = s.query(RecommendationEvent).filter_by(recommendation_id=rec.id, event_type="SL_UPDATED").one().id
    rows = s.query(PublicationDelivery).filter_by(recommendation_id=rec.id, operation="UPDATE").all()
    assert len(rows) == 1, "a committed stop edit must enqueue exactly one card UPDATE row"
    assert rows[0].telegram_channel_id == CHANNEL
    assert rows[0].idempotency_key == f"recommendation:{rec.id}:channel:{CHANNEL}:operation:UPDATE:event:event:{event_id}"
    assert rows[0].status == "PENDING"


async def test_a_failing_independent_read_is_read_failed_and_does_not_disturb_the_caller(registry, monkeypatch):
    s = registry()
    rec = _make_rec(s, 7803)
    repo = RecommendationRepository()
    svc, _ = _service(repo)
    svc.active_triggers = {"BTCUSDT:Futures": [{"id": rec.id, "item_type": "recommendation", "stop_loss": Decimal("59565")}]}

    def boom():
        raise RuntimeError("factory down")
    monkeypatch.setattr(uow, "_session_factory", boom)

    assert svc.reconcile_stop_from_db("recommendation", rec.id) == "read_failed"
    assert registry.registry.has() and registry() is s and rec in s
    assert repo._to_entity(rec) is not None


async def test_independent_read_session_never_commits_rolls_back_or_removes_the_callers_work(registry):
    s = registry()
    rec = _make_rec(s, 7804)
    rec.notes = "uncommitted caller edit"  # pending, not committed
    assert rec in s.dirty

    with uow.independent_read_session() as other:
        assert other is not s
        assert other.query(Recommendation.notes).filter(Recommendation.id == rec.id).scalar() is None  # not visible: uncommitted

    assert registry.registry.has() and registry() is s
    assert rec in s.dirty and rec.notes == "uncommitted caller edit", "the caller's pending work must be untouched"
    s.rollback()


async def test_independent_read_session_is_closed_on_error(registry):
    seen = {}
    with pytest.raises(ValueError):
        with uow.independent_read_session() as other:
            seen["s"] = other
            raise ValueError("x")
    assert not seen["s"].in_transaction()


class _SpySession(Session):
    """Real Session that records the lifecycle calls made on it."""
    calls = []

    def commit(self):
        type(self).calls.append("commit")
        return super().commit()

    def rollback(self):
        type(self).calls.append("rollback")
        return super().rollback()

    def close(self):
        type(self).calls.append("close")
        return super().close()


@pytest.fixture()
def spy_factory(tmp_path, monkeypatch):
    """A DEDICATED throwaway SQLite engine (own pool), so connection counts are exact and independent of other tests
    that leave connections checked out on the shared session-scoped engine."""
    from sqlalchemy import create_engine
    engine = create_engine(f"sqlite:///{tmp_path / 'spy.db'}")
    Base.metadata.create_all(engine)
    _SpySession.calls = []
    factory = sessionmaker(bind=engine, expire_on_commit=False, class_=_SpySession)
    monkeypatch.setattr(uow, "_session_factory", factory)
    yield engine
    engine.dispose()


async def test_independent_read_session_returns_its_connection_and_never_commits_on_the_normal_path(spy_factory):
    engine = spy_factory
    before = engine.pool.checkedout()
    with uow.independent_read_session() as other:
        other.query(Recommendation.id).first()  # a real read opens a real transaction and checks out a connection
        assert other.in_transaction()
        assert engine.pool.checkedout() == before + 1
    assert engine.pool.checkedout() == before, "the connection must be back in the pool"
    assert not other.in_transaction()
    assert "commit" not in _SpySession.calls, "a read-only helper must never commit"
    assert "rollback" in _SpySession.calls and _SpySession.calls.count("close") == 1


async def test_independent_read_session_returns_its_connection_and_never_commits_on_the_exception_path(spy_factory):
    engine = spy_factory
    before = engine.pool.checkedout()
    with pytest.raises(ValueError):
        with uow.independent_read_session() as other:
            other.query(Recommendation.id).first()
            assert engine.pool.checkedout() == before + 1
            raise ValueError("x")
    assert engine.pool.checkedout() == before
    assert "commit" not in _SpySession.calls
    assert "rollback" in _SpySession.calls and _SpySession.calls.count("close") == 1


async def test_reconcile_read_uses_one_owned_session_closed_without_commit_and_the_pool_is_balanced(registry, spy_factory):
    s = registry()  # registry fixture runs first and binds _session_factory; spy_factory then replaces it
    rec = _make_rec(s, 7805)
    repo = RecommendationRepository()
    svc, _ = _service(repo)
    svc.active_triggers = {"BTCUSDT:Futures": [{"id": rec.id, "item_type": "recommendation", "stop_loss": Decimal("59565")}]}
    _SpySession.calls = []
    before = spy_factory.pool.checkedout()  # the spy engine is empty (its own file): the read finds no row, which is fine here

    svc.reconcile_stop_from_db("recommendation", rec.id)

    assert _SpySession.calls.count("close") >= 1 and "commit" not in _SpySession.calls
    assert spy_factory.pool.checkedout() == before
    assert registry.registry.has() and registry() is s and rec in s


async def test_registry_close_all_returns_connections_leaked_into_other_task_scopes(registry, db_engine):
    """A session opened in another asyncio task's scope holds its pool connection past the test unless the
    teardown closes every scope (the hardening call above; deleting it makes this test fail)."""
    entered, hold = asyncio.Event(), asyncio.Event()

    async def leak():
        leaked = registry()                  # this task's own scope: its own session
        leaked.execute(text("SELECT 1"))     # begins a transaction: the connection stays checked out
        entered.set()
        await hold.wait()

    baseline = db_engine.pool.checkedout()
    task = asyncio.create_task(leak())
    await asyncio.wait_for(entered.wait(), timeout=5)      # an exception in leak() must not hang the test
    await asyncio.sleep(0)                                 # a leak() that lost its hold.wait() runs out here
    assert not task.done()                                 # the leak is still parked: the live-other-task scenario
    assert db_engine.pool.checkedout() == baseline + 1     # its connection is checked out on top of the baseline
    _close_all_scopes(registry)                            # the fixture teardown's hardening call, pinned
    assert db_engine.pool.checkedout() == baseline         # every leaked connection is back in the pool
    hold.set()
    await task

