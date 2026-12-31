# tests/conftest.py (NEW FILE)
"""
Fixtures and test setup for the Pytest suite.
"""

import pytest
import os
from unittest.mock import MagicMock, AsyncMock

# Set test environment variables BEFORE any application code is imported.
os.environ["DATABASE_URL"] = "sqlite:///./test.db"
os.environ["TELEGRAM_BOT_TOKEN"] = "123:fake_token"
os.environ["ENV"] = "test"
os.environ.setdefault("WEB_PERSONAL_READS_ENABLED", "true")  # Isolated existing read-model contract tests.
# Legacy candidate-row fixtures predate the one-reading rule; tests of the rule itself set this to "1" (owner 59622091).
os.environ.setdefault("HISTORICAL_REQUIRE_AI_READING", "0")
# Test fixtures run on databases that may predate the provider-throttle migration. The opt-out
# is constructor injection from this fixture - code only, never an environment/config switch.
from capitalguard.infrastructure.market.provider_throttle import ProviderThrottleStore as _Pts


@pytest.fixture(autouse=True)
def _audit_quota_pause_isolation():
    # The collective-audit quota pause is process-global product state: a
    # rate-limited reading sets _AUDIT_PROBE_NEEDED (and a pause deadline)
    # that only a later successful probe clears. In one pytest process
    # under pytest-randomly that state leaked into unrelated tests, whose
    # _guard_attempt() then raised _AuditQuotaPause (CI on bc2ee35:
    # test_one_core_request_many_attempts_never_publishes_one_call).
    # Each test starts and ends with no inherited quota pause; a test
    # that exercises the pause sets it up inside itself.
    from capitalguard.application.services import channel_audit_service as _audit
    _audit._AUDIT_PAUSE_UNTIL = None
    _audit._AUDIT_PROBE_NEEDED = False
    yield
    _audit._AUDIT_PAUSE_UNTIL = None
    _audit._AUDIT_PROBE_NEEDED = False


@pytest.fixture(autouse=True)
def _resource_governor_isolation():
    # The resource governor is process-global product state: /ready
    # publishes live degradation into it and deferrable lanes
    # (simulation/audit) pause on it.  In one pytest process under
    # pytest-randomly a readiness test that observed degradation
    # left the governor degraded, so later Q9 cycle tests were
    # deferred before their cycle ran and their summary lines never
    # appeared (CI on 18b75f14: three Q9 cases).  Each test starts
    # and ends with a fresh governor, exactly as a new process; a
    # test that exercises degradation sets it up inside itself.
    from capitalguard.infrastructure.resource_priority import governor
    governor._reset_for_test_isolation()
    yield
    governor._reset_for_test_isolation()


@pytest.fixture(autouse=True)
def _blind_clock_isolation():
    # The /ready feed-blind confirmation clocks are process-global
    # product state: a no-tick observation starts _BLIND_FIRST_SEEN
    # and only a tick, an empty trigger set, or the startup grace
    # clears it. In one pytest process under pytest-randomly that
    # state leaked between tests (CI #8387: a leaked stamp added
    # alert_feed_blind to an unrelated public /ready summary once
    # the suite outlived the 180s grace). Each test starts and ends
    # with fresh clocks, exactly as a new process; a test that
    # exercises blindness sets its stamp up inside itself. Only an
    # already-imported API module is touched -- importing it here
    # would force its import order on every test.
    import sys

    def _reset():
        api_main = sys.modules.get("capitalguard.interfaces.api.main")
        if api_main is None:
            return
        for name in ("_BLIND_FIRST_SEEN", "_BLIND_FIRST_SEEN_SPOT"):
            state = getattr(api_main, name, None)
            if isinstance(state, list) and state:
                state[0] = None

    _reset()
    yield
    _reset()


@pytest.fixture(autouse=True)
def _aggtrades_budget_isolation():
    # The aggTrades REST weight budget is ONE process-wide executor per
    # venue by design (reviewer HOLD 2026-12-29, cause 2): backfill
    # paging, the timed Spot price and fetch_agg_trades all draw from
    # it. In one pytest process a paging-heavy test would drain the
    # burst and make unrelated later tests wait on refill. Each test
    # starts and ends with the declared production budgets; a test
    # that exercises the budget shrinks it inside itself.
    from capitalguard.infrastructure.market.aggtrades_budget import (
        reset_aggtrades_budgets)
    reset_aggtrades_budgets()
    yield
    reset_aggtrades_budgets()


@pytest.fixture(autouse=True, scope="session")
def _provider_throttle_fixture_store():
    import capitalguard.infrastructure.market.binance_client as _bc
    previous = _bc._THROTTLE_STORE
    _bc._THROTTLE_STORE = _Pts(allow_missing_table=True)
    yield
    _bc._THROTTLE_STORE = previous

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.boot import build_services

@pytest.fixture(scope="session")
def db_engine():
    """Creates a test database engine and handles schema creation/teardown."""
    # isolation_level=None: driver-level autocommit so SQLAlchemy emits a real BEGIN for
    # connection.begin(). The pysqlite dialect default (legacy "") defers BEGIN, so the first
    # SAVEPOINT became the outermost statement and its RELEASE committed for real, letting rows
    # from one test leak into another (order-dependent failures under pytest-randomly).
    engine = create_engine(os.environ["DATABASE_URL"], echo=False, isolation_level=None)
    Base.metadata.create_all(engine)
    yield engine
    Base.metadata.drop_all(engine)
    if os.path.exists("./test.db"):
        os.remove("./test.db")

@pytest.fixture(scope="function")
def db_session(db_engine):
    """Provides a clean, transactional database session for each test function."""
    connection = db_engine.connect()
    # Explicit driver-level BEGIN. The pysqlite dialect emits no BEGIN before the session's first
    # SAVEPOINT (lazy autobegin only fires on DML), so with connection.begin() alone the session's
    # savepoint became the outermost statement and its RELEASE committed the transaction for real:
    # rows from one test leaked into the next (order-dependent failures under pytest-randomly).
    connection.exec_driver_sql("BEGIN")
    # create_savepoint: the session's own transaction is ALWAYS a SAVEPOINT inside that real BEGIN,
    # so a test (or service code) calling session.commit() only releases the SAVEPOINT and the
    # teardown ROLLBACK still undoes everything.
    Session = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
    session = Session()

    yield session

    session.close()
    connection.exec_driver_sql("ROLLBACK")
    connection.close()

@pytest.fixture(scope="function")
def services(db_session):
    """
    Builds the application services with mocked external dependencies (like the notifier).
    Crucially, it uses the real database session for integration testing.
    """
    # Mock the Telegram Notifier to prevent real API calls
    mock_notifier = MagicMock()
    mock_notifier.post_to_channel = AsyncMock(return_value=(12345, 67890))
    mock_notifier.edit_recommendation_card_by_ids = AsyncMock(return_value=True)
    
    # Build services, but inject our mock notifier
    app_services = build_services()
    app_services["notifier"] = mock_notifier

    # Pin the price input the creation guard reads. CreationService's
    # wrong-side LIMIT/STOP guard calls get_cached_price(force_refresh=True),
    # which reaches Binance REST live: on CI run 52505149539 (main 35ede30)
    # the network answered (BTC ~48.2k, ETH 1546.84) and six tests creating
    # fixed LONG LIMIT entries (BTC 60000 / ETH 3000) through this fixture
    # were rejected as wrong-side, while the same head passed when no live
    # price came back. Fixture-built services must not read the live
    # market, so the price is pinned unverifiable (None) -- the production
    # contract's allowed branch for LIMIT creation. A test that exercises
    # the known-price guard overrides get_cached_price on this shared
    # instance with its own pinned price, as the dedicated guard tests do.
    app_services["price_service"].get_cached_price = AsyncMock(return_value=None)
    
    # Inject the test db_session into services that need it for their internal logic
    # (This is a simplified approach for demonstration)
    
    return app_services

# ---------------------------------------------------------------------------
# Flake-class guard: leaked pending asyncio tasks.
# A task still pending when it is garbage collected makes asyncio log
# "Task was destroyed but it is pending!". Because GC timing is arbitrary, the
# message used to surface inside an unrelated later test (the webapp validation
# boundary flake). This guard collects garbage at the end of every test, so the
# message is raised in the test that leaked the task, and fails that test.
# Known limit: a task leaked on a loop kept alive by asyncio.set_event_loop() is
# never destroyed (the policy thread-local holds the loop), so this guard cannot
# see that shape. Create loops without set_event_loop() and close them.
# ---------------------------------------------------------------------------
import gc
import logging


class _TaskDestroyedCatcher(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.ERROR)
        self.messages = []

    def emit(self, record):
        try:
            text = record.getMessage()
        except Exception:  # pragma: no cover - defensive
            text = str(record.msg)
        if "Task was destroyed but it is pending" in text:
            self.messages.append(text)


import weakref

_LIVE_TASKS = weakref.WeakSet()


def _install_task_counter():
    """Track created tasks so the (slow) full GC runs only after tests that left a task pending."""
    import asyncio.base_events as _be

    if getattr(_be.BaseEventLoop.create_task, "_cg_counted", False):
        return
    _orig = _be.BaseEventLoop.create_task

    def create_task(self, *args, **kwargs):
        task = _orig(self, *args, **kwargs)
        try:
            _LIVE_TASKS.add(task)
        except TypeError:  # pragma: no cover - non weak-referenceable task type
            pass
        return task

    create_task._cg_counted = True
    _be.BaseEventLoop.create_task = create_task


_install_task_counter()


@pytest.fixture(autouse=True)
def _fail_on_leaked_asyncio_task():
    """Fail the test that leaks a pending asyncio task (cancel and await it, or close its loop)."""
    _LIVE_TASKS.clear()
    catcher = _TaskDestroyedCatcher()
    aio_logger = logging.getLogger("asyncio")
    aio_logger.addHandler(catcher)
    try:
        yield
        pending = any(not t.done() for t in list(_LIVE_TASKS))
        _LIVE_TASKS.clear()  # each task is examined once, in the test that created it
        if pending:
            gc.collect()
    finally:
        aio_logger.removeHandler(catcher)
    if catcher.messages:
        pytest.fail(
            "asyncio 'Task was destroyed but it is pending!' during this test: a task was leaked. "
            "Cancel and await every task you create, and close every event loop you open. "
            + " | ".join(catcher.messages[:3]),
            pytrace=False,
        )
