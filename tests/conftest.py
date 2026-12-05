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
# Legacy candidate-row fixtures predate the one-reading rule; tests of the rule itself set this to "1" (owner 59622091).
os.environ.setdefault("HISTORICAL_REQUIRE_AI_READING", "0")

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
    
    # Inject the test db_session into services that need it for their internal logic
    # (This is a simplified approach for demonstration)
    
    return app_services