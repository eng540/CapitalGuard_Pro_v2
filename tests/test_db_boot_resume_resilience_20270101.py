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
        ("binance", "futures", "BTCUSDT"),
        ("binance", "futures", "ETHUSDT"),
        ("binance", "futures", "SOLUSDT"),
        ("binance", "spot", "XRPUSDT"),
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
