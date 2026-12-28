"""Public /ready 503 names its failed gating checks (2026-12-29).

Live evidence: on 2026-12-28 /ready sat at 503 for hours with a body
that named no sub-reason and no log line, so the cause could not be
told apart from outside the container. The 503 body now adds
failed_checks -- fixed check names only, never a value, count, symbol,
or task name -- and one warning is logged per transition / reason
change. The 200 body is byte-for-byte the previous five fields.
"""
import logging
from unittest.mock import MagicMock

import pytest

pytest.importorskip("fastapi.testclient", reason="FastAPI test client")
from fastapi.testclient import TestClient

from capitalguard.interfaces.api import main as api_main
from capitalguard.interfaces.api.main import app

SUMMARY_FIELDS = {"status", "ai_service", "ptb_persistence_backend",
                  "build_commit", "build_commit_state"}


@pytest.fixture
def ready_state(monkeypatch):
    alert = MagicMock()
    alert.is_running.return_value = True
    alert.last_tick_age_seconds.return_value = 2.5
    alert.symbol_tick_ages.return_value = {"BTCUSDT:Futures": 2.5}
    alert.degraded_symbols.return_value = []
    alert.scalar_spot_trigger_count.return_value = 0
    alert.other_spot_trigger_count.return_value = 0
    for attr, value in {
        "ready": True, "ptb_app": MagicMock(),
        "services": {"alert_service": alert},
        "runtime_status": "ready", "degraded_tasks": set(),
        "ptb_persistence_backend": "postgresql",
    }.items():
        monkeypatch.setattr(app.state, attr, value, raising=False)
    monkeypatch.delenv("ALERT_SPOT_FEED_ENABLED", raising=False)
    monkeypatch.setattr(api_main, "_ai_service_status", lambda: ("ok", 1.0))
    monkeypatch.setattr(api_main, "_READY_LAST_LOGGED_FAILED", ())
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "a" * 40)
    return alert


def test_ready_200_body_unchanged_without_failed_checks(ready_state):
    r = TestClient(app).get("/ready")
    assert r.status_code == 200
    assert r.json() == {
        "status": "ok", "ai_service": "ok", "build_commit": "a" * 40,
        "build_commit_state": "declared",
        "ptb_persistence_backend": "postgresql",
    }
    assert "failed_checks" not in r.text


@pytest.mark.parametrize("mutate,expected", [
    (lambda alert: setattr(app.state, "ready", False),
     ["startup_complete"]),
    (lambda alert: setattr(app.state, "degraded_tasks", {"secret-task-name"}),
     ["background_tasks"]),
    (lambda alert: setattr(alert.is_running, "return_value", False),
     ["alert_service_thread"]),
    (lambda alert: setattr(alert.degraded_symbols, "return_value",
                           ["BTCUSDT:Futures", "ETHUSDT:Futures"]),
     ["alert_degraded_symbols"]),
    # Spot degradation is named as itself, not merged into feed blindness.
    (lambda alert: setattr(alert.scalar_spot_trigger_count, "return_value", 3),
     ["alert_scalar_spot_degradation"]),
])
def test_ready_503_names_failed_checks_without_values(ready_state, mutate, expected):
    mutate(ready_state)
    r = TestClient(app).get("/ready")
    assert r.status_code == 503
    detail = r.json()["detail"]
    assert set(detail) == SUMMARY_FIELDS | {"failed_checks"}
    assert detail["status"] == "not_ready"
    assert detail["failed_checks"] == expected
    # Names only: no symbol, task name, count, or checks payload leaks.
    for leaked in ("BTCUSDT", "ETHUSDT", "secret-task-name", '"checks"',
                   "alert_symbols_watched", "alert_last_tick_age_seconds"):
        assert leaked not in r.text


def test_ready_503_names_ai_degradation(ready_state, monkeypatch):
    monkeypatch.setattr(api_main, "_ai_service_status", lambda: ("degraded", 1.0))
    r = TestClient(app).get("/ready")
    assert r.status_code == 503
    assert r.json()["detail"]["failed_checks"] == ["ai_service_status"]


def test_ready_503_multiple_reasons_in_stable_order(ready_state):
    app.state.degraded_tasks = {"secret-task-name"}
    ready_state.degraded_symbols.return_value = ["BTCUSDT:Futures"]
    ready_state.is_running.return_value = False
    r = TestClient(app).get("/ready")
    assert r.status_code == 503
    assert r.json()["detail"]["failed_checks"] == [
        "background_tasks", "alert_service_thread", "alert_degraded_symbols"]


def test_ready_warning_once_per_transition_or_reason_change(ready_state, caplog):
    client = TestClient(app)
    with caplog.at_level(logging.WARNING, logger=api_main.__name__):
        ready_state.is_running.return_value = False
        assert client.get("/ready").status_code == 503
        assert client.get("/ready").status_code == 503  # same set: silent
        app.state.degraded_tasks = {"secret-task-name"}
        assert client.get("/ready").status_code == 503  # reason changed
        ready_state.is_running.return_value = True
        app.state.degraded_tasks = set()
        assert client.get("/ready").status_code == 200  # recovery: silent
        ready_state.is_running.return_value = False
        assert client.get("/ready").status_code == 503  # re-armed: logs again
    warnings = [rec.getMessage() for rec in caplog.records
                if rec.getMessage().startswith("Readiness not_ready")]
    assert warnings == [
        "Readiness not_ready: failed_checks=alert_service_thread",
        "Readiness not_ready: failed_checks=background_tasks,alert_service_thread",
        "Readiness not_ready: failed_checks=alert_service_thread",
    ]
    assert "secret-task-name" not in caplog.text
