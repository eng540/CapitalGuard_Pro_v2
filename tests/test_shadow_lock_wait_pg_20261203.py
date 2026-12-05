"""Real PostgreSQL: a second discover_source on the same shadow channel fails within seconds instead of waiting forever,
and works after rollback / once the first transaction ends. Skipped when no PostgreSQL is available."""
import os
import time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services import frictionless_ingestion_service as f
from capitalguard.infrastructure.db.models.base import Base

CHANNEL = -1001234567890


@pytest.fixture(scope="module")
def pg_engine(tmp_path_factory):
    try:
        import pgserver
    except ImportError:
        pytest.skip("pgserver not installed")
    server = pgserver.get_server(tmp_path_factory.mktemp("pg_lock"), cleanup_mode="stop")
    engine = create_engine(server.get_uri().replace("postgresql://", "postgresql+psycopg2://", 1))
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()
    server.cleanup()


def _discover(session):
    return f.FrictionlessIngestionService().discover_source(session, telegram_channel_id=CHANNEL, title="t", username="u", discovered_by_user_id=None)


def test_second_discover_fails_fast_then_works(pg_engine, monkeypatch):
    monkeypatch.setattr(f, "SHADOW_LOCK_WAIT_MS", 1500)
    Session = sessionmaker(bind=pg_engine)
    a, b = Session(), Session()
    try:
        _discover(a)
        a.commit()
        _discover(a)  # a holds the row lock (transaction open)
        t0 = time.monotonic()
        with pytest.raises(OperationalError):
            _discover(b)
        assert time.monotonic() - t0 < 5
        b.rollback()
        a.commit()
        _discover(b)  # works after the first transaction ended
        b.commit()
    finally:
        a.close()
        b.close()
