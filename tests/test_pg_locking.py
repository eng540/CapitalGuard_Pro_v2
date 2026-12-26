"""B1: real-PostgreSQL locking proofs (advisory lock + SELECT FOR UPDATE). Skipped unless CG_TEST_PG_URL is a
loopback/socket cg_test* database on the cluster named by CG_TEST_PG_CLUSTER_ID (fixture TRUNCATEs tables)."""
import os
import threading
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

URL = os.environ.get("CG_TEST_PG_URL", "")
from tests.test_pg_migrations_roundtrip import _parse, _is_local  # noqa: E402

DBNAME, _HOST = _parse(URL)
pytestmark = pytest.mark.skipif(
    not (URL.startswith("postgresql") and DBNAME.startswith("cg_test") and _is_local(_HOST)),
    reason="set CG_TEST_PG_URL to a local cg_test* PostgreSQL database",
)


@pytest.fixture(scope="module")
def engine():
    from capitalguard.infrastructure.db.models.base import Base
    import capitalguard.infrastructure.db.models  # noqa: F401  (register all tables)

    eng = create_engine(URL, pool_size=20)
    with eng.connect() as c:
        actual = str(c.execute(text("select system_identifier from pg_control_system()")).scalar())
    if actual != os.environ.get("CG_TEST_PG_CLUSTER_ID", ""):
        eng.dispose()
        pytest.skip("CG_TEST_PG_CLUSTER_ID does not match the disposable cluster (refusing to TRUNCATE)")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def factory(engine):
    # Bounded TRUNCATE: a session leaked by an earlier test (open
    # transaction holding locks on users) must fail this setup named
    # in seconds, never hang the whole PG step to its 20-minute cap
    # (CI 2026-12-26: one caplog failure before s.close() leaked the
    # session and every later factory setup blocked on TRUNCATE).
    with engine.begin() as c:
        c.execute(text("SET LOCAL lock_timeout = '10s'"))
        c.execute(text("TRUNCATE users, scoped_identity_counters CASCADE"))
    maker = sessionmaker(bind=engine, expire_on_commit=False)
    sessions = []

    class _TrackingFactory:
        """sessionmaker stand-in (call + begin + attribute delegation)
        that registers every session for teardown cleanup."""

        def __call__(self, **kwargs):
            session = maker(**kwargs)
            sessions.append(session)
            return session

        def begin(self):
            from contextlib import contextmanager

            @contextmanager
            def _begin():
                session = self()
                try:
                    yield session
                    session.commit()
                except Exception:
                    session.rollback()
                    raise
                finally:
                    session.close()

            return _begin()

        def __getattr__(self, name):
            return getattr(maker, name)

    yield _TrackingFactory()
    # Isolation backstop: whatever a test left open (failed assert
    # before commit/close, thread session) is rolled back and closed
    # here, so its locks can never cascade into the next test.
    for session in sessions:
        try:
            session.rollback()
        except Exception:
            pass
        session.close()


def _run_threads(n, fn):
    barrier = threading.Barrier(n)
    out, errs = [], []

    def target(i):
        try:
            barrier.wait(10)
            out.append(fn(i))
        except Exception as exc:  # noqa: BLE001
            errs.append(exc)

    ts = [threading.Thread(target=target, args=(i,)) for i in range(n)]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert not errs, errs
    return out


def test_scoped_counter_first_row_race_gives_unique_values(factory):
    from capitalguard.application.services.identity_service import IdentityService

    def alloc(_):
        s = factory()
        try:
            v = IdentityService._next_value(s, "ANALYST_RECOMMENDATION", 42)
            s.commit()
            return v
        finally:
            s.close()

    vals = _run_threads(12, alloc)
    assert sorted(vals) == list(range(1, 13))


def test_scoped_counter_sustained_contention_is_gapless(factory):
    from capitalguard.application.services.identity_service import IdentityService

    def alloc(_):
        got = []
        for _ in range(5):
            s = factory()
            try:
                got.append(IdentityService._next_value(s, "TRADER_TRADE", 7))
                s.commit()
            finally:
                s.close()
        return got

    vals = [v for chunk in _run_threads(8, alloc) for v in chunk]
    assert sorted(vals) == list(range(1, 41))


def test_scoped_counter_rollback_does_not_burn_values(factory):
    from capitalguard.application.services.identity_service import IdentityService

    s = factory()
    assert IdentityService._next_value(s, "CHANNEL_CODE", 0) == 1
    s.rollback()
    s.close()
    s = factory()
    assert IdentityService._next_value(s, "CHANNEL_CODE", 0) == 1
    s.commit()
    s.close()


def test_recommendation_get_for_update_blocks_second_writer_until_commit(factory, engine):
    from capitalguard.infrastructure.db.models import OrderTypeEnum, Recommendation, RecommendationStatusEnum, User
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    s0 = factory()
    u = User(telegram_user_id=555, user_type="ANALYST", is_active=True)
    s0.add(u)
    s0.flush()
    rec = Recommendation(
        analyst_id=u.id, asset="BTCUSDT", side="LONG", entry=Decimal("1"), stop_loss=Decimal("0.5"), targets=[],
        status=RecommendationStatusEnum.PENDING, order_type=OrderTypeEnum.LIMIT,
    )
    s0.add(rec)
    s0.commit()
    rec_id = rec.id
    s0.close()

    repo = RecommendationRepository()
    holder = factory()
    assert repo.get_for_update(holder, rec_id) is not None  # holder now owns the row lock

    waiter = factory()
    waiter.execute(text("SET LOCAL lock_timeout = '300ms'"))
    with pytest.raises(OperationalError) as ei:
        repo.get_for_update(waiter, rec_id)
    assert "lock timeout" in str(ei.value).lower() or "LockNotAvailable" in repr(ei.value)
    waiter.rollback()
    waiter.close()

    holder.commit()  # release
    holder.close()
    after = factory()
    after.execute(text("SET LOCAL lock_timeout = '300ms'"))
    assert repo.get_for_update(after, rec_id).id == rec_id
    after.rollback()
    after.close()
