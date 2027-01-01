"""Regression: the post-commit stop verification read must not tear down the CALLER's unit of work.

Defect seen live (private paper, 2026-11-30): AlertService.reconcile_stop_from_db read through session_scope(). In the
same asyncio task that call shares the caller's task-scoped session and its finally block removes it from the registry,
so the recommendation the caller just committed became detached. _to_entity then hit DetachedInstanceError, returned
None, and _commit_and_dispatch silently skipped notify_card_update: no UPDATE outbox row, stale channel card.

These tests use the REAL task-scoped registry, the REAL session_scope, the REAL reconcile, the REAL _to_entity and the
REAL outbox service on the SQLite test DB. Nothing patches session_scope. Offline; this is not live-runtime proof."""
import asyncio
import threading
import time
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import IllegalStateChangeError
from sqlalchemy.orm import Session, close_all_sessions, scoped_session, sessionmaker
try:  # SQLAlchemy's process-wide session registry (a WeakValueDictionary)
    from sqlalchemy.orm.session import _sessions as _all_sessions
except ImportError:  # pragma: no cover - registry moved: fall back below
    _all_sessions = None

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
    User,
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
    fine in test teardown, never to be called mid-test.

    Snapshot first, then close: close_all_sessions() iterates the registry
    (a WeakValueDictionary) while closing, so a session created or garbage
    collected by a background thread/task during teardown changes the dict
    mid-iteration and the teardown itself raises "RuntimeError: dictionary
    changed size during iteration" (CI run 52991892509, attributed to
    test_two_concurrent_confirmations_schedule_one_recapture, whose own
    code creates no session). Taking the snapshot is a microseconds-wide
    window instead of the whole close pass; retry it if a mutation lands
    inside even that window. Sessions created after the snapshot are the
    next teardown's to close, exactly as a late creation escaped the old
    iteration once it had passed.

    The snapshot is process-wide, so it also holds sessions owned by live
    background threads from earlier tests (evaluation-checkpoints lease
    renewal/flush, alertservice-bg, to_thread writes -- each creates its
    own session and commits it). A Session is not thread-safe: closing
    such a session from teardown while its owner is mid-commit raises
    IllegalStateChangeError ("Method 'close()' can't be called here;
    method '_prepare_impl()' is already in progress", CI on 995ef891,
    attributed to two tests that create no committing thread). That error
    is the signal of a live owner mid-operation, not of a leaked idle
    session: wait for the operation to finish (a commit is finite), then
    close the now-idle session so its connection still returns. A session
    still mid-operation after the bounded wait belongs to an owner that
    is still working and closes/returns its own connection; fighting it
    from teardown is the failure itself, so it is left to its owner (and
    to the next teardown's snapshot once idle)."""
    deadline = time.monotonic() + 10
    if _all_sessions is None:  # pragma: no cover - registry moved
        while True:
            try:
                close_all_sessions()
                return
            except (RuntimeError, IllegalStateChangeError):
                if time.monotonic() >= deadline:
                    return
                time.sleep(0.005)
    for _ in range(100):
        try:
            snapshot = list(_all_sessions.values())
            break
        except RuntimeError:
            continue
    else:  # pragma: no cover - 100 mutations inside the snapshot window
        snapshot = list(_all_sessions.values())
    pending = snapshot
    while pending:
        busy = []
        for sess in pending:
            try:
                sess.close()
            except IllegalStateChangeError:
                busy.append(sess)  # live owner mid-operation: retry below
        if not busy or time.monotonic() >= deadline:
            return
        pending = busy
        time.sleep(0.005)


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


async def test_close_all_scopes_survives_sessions_created_and_collected_concurrently(registry, db_engine):
    """CI run 52991892509: teardown raised "dictionary changed size during
    iteration" because close_all_sessions() iterates SQLAlchemy's weak
    session registry while closing, and a background thread/task creating
    or dropping a Session mutates that dict mid-iteration. The snapshot in
    _close_all_scopes must absorb concurrent creation/collection and still
    return a leaked session's connection."""
    import gc
    import threading

    stop = threading.Event()

    def churn():
        while not stop.is_set():
            batch = [Session() for _ in range(50)]
            del batch
            gc.collect()

    threads = [threading.Thread(target=churn, daemon=True) for _ in range(4)]
    for t in threads:
        t.start()
    keep = [Session() for _ in range(500)]  # a long registry: a wide iteration window
    try:
        baseline = db_engine.pool.checkedout()
        leaked = registry()
        leaked.execute(text("SELECT 1"))
        assert db_engine.pool.checkedout() == baseline + 1
        for _ in range(20):  # none of these may raise, however the registry mutates
            _close_all_scopes(registry)
        assert db_engine.pool.checkedout() == baseline  # the leaked connection is back
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=10)
        del keep


async def test_close_all_scopes_waits_out_a_foreign_session_mid_commit(registry, db_engine):
    """CI on 995ef891: teardown raised IllegalStateChangeError (close racing
    commit) in tests that create no committing thread. The process-wide
    snapshot also holds sessions owned by live background threads from
    earlier tests (checkpoint/lease renewal commits its own session); a
    Session is not thread-safe, so closing it mid-commit raises. Teardown
    must wait out the owner's finite commit, let it land, then close the
    idle session and return its connection -- never fight the owner.

    The race is proven, not timed (reviewer 20398): the owner's commit is
    held open until teardown's first close of the foreign session has
    actually raised IllegalStateChangeError, observed by wrapping
    foreign.close. Only that observed failure signals the release of the
    commit -- no timer -- so a teardown that never raced the commit (or
    gave up on the first failure instead of retrying) cannot pass: the
    first close must fail, a later close must succeed, and teardown must
    return only after the commit has finished."""
    foreign = sessionmaker(bind=db_engine, expire_on_commit=False)()
    foreign.add(User(telegram_user_id=7806, first_name="A"))
    foreign.flush()  # connection checked out, row uncommitted
    in_commit, release = threading.Event(), threading.Event()
    first_close_failed, commit_finished = threading.Event(), threading.Event()
    close_outcomes = []  # "illegal-state" / "closed", in teardown call order
    closed_after_commit = []  # commit_finished at each successful close

    @event.listens_for(foreign, "before_commit")
    def _hold_commit(sess):
        in_commit.set()
        release.wait(timeout=10)  # commit in progress, held open

    @event.listens_for(foreign, "after_commit")
    def _commit_finished(sess):
        commit_finished.set()

    real_close = foreign.close

    def observed_close():
        try:
            result = real_close()
        except IllegalStateChangeError:
            close_outcomes.append("illegal-state")
            if not first_close_failed.is_set():
                first_close_failed.set()
                release.set()  # the proven race, and only it, frees the commit
            raise
        close_outcomes.append("closed")
        closed_after_commit.append(commit_finished.is_set())
        return result

    foreign.close = observed_close
    errors = []

    def owner():
        try:
            foreign.commit()  # the owner never closes: leaked after commit
        except BaseException as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    baseline = db_engine.pool.checkedout()
    thread = threading.Thread(target=owner, name="foreign-committer", daemon=True)
    thread.start()
    teardown_returned_after_commit = False
    try:
        assert in_commit.wait(timeout=10), "owner commit never started"
        _close_all_scopes(registry)  # must not raise IllegalStateChangeError
        teardown_returned_after_commit = commit_finished.is_set()
    finally:
        release.set()
        thread.join(timeout=10)
        foreign.close = real_close
    assert not thread.is_alive() and errors == []
    assert first_close_failed.is_set(), \
        "teardown never raced the commit: no close raised IllegalStateChangeError"
    assert close_outcomes and close_outcomes[0] == "illegal-state", \
        f"first close must fail mid-commit, got {close_outcomes}"
    assert "closed" in close_outcomes[1:], \
        f"a later close must succeed after the commit, got {close_outcomes}"
    assert closed_after_commit and all(closed_after_commit), \
        "the successful close must happen only after the commit finished"
    assert teardown_returned_after_commit, \
        "teardown must return only after the owner's commit finished"
    assert db_engine.pool.checkedout() <= baseline - 1  # foreign connection returned by teardown
    check = sessionmaker(bind=db_engine, expire_on_commit=False)()
    try:
        assert check.query(User).filter_by(telegram_user_id=7806).count() == 1, \
            "the owner's commit must land, not be rolled back by teardown"
    finally:
        check.close()
