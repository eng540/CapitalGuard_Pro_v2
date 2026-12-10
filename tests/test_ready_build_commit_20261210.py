""" /ready exposes the serving build commit (RAILWAY_GIT_COMMIT_SHA) so the
running build is provable from the outside. None when not running on Railway.
"""
import pytest
from unittest.mock import MagicMock

pytest.importorskip("fastapi.testclient", reason="FastAPI test client")
from fastapi.testclient import TestClient

from capitalguard.interfaces.api.main import app


@pytest.fixture
def ready_state():
    saved = {
        "ready": app.state.ready,
        "ptb_app": app.state.ptb_app,
        "services": app.state.services,
        "runtime_status": app.state.runtime_status,
        "degraded": set(app.state.degraded_tasks),
    }
    alert = MagicMock()
    alert.is_running.return_value = True
    alert.last_tick_age_seconds.return_value = 2.5
    alert.symbol_tick_ages.return_value = {"BTCUSDT:Futures": 2.5}
    alert.degraded_symbols.return_value = []
    app.state.ready = True
    app.state.ptb_app = MagicMock()
    app.state.services = {"alert_service": alert}
    app.state.runtime_status = "ready"
    app.state.degraded_tasks.clear()
    yield alert
    app.state.ready = saved["ready"]
    app.state.ptb_app = saved["ptb_app"]
    app.state.services = saved["services"]
    app.state.runtime_status = saved["runtime_status"]
    app.state.degraded_tasks.clear()
    app.state.degraded_tasks.update(saved["degraded"])


def test_ready_exposes_build_commit_when_set(ready_state, monkeypatch):
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "b1a080b02cc2d7ec1f9d937966a1676b3c810658")
    r = TestClient(app).get("/ready")
    assert r.status_code == 200
    assert r.json()["build_commit"] == "b1a080b02cc2d7ec1f9d937966a1676b3c810658"


def test_ready_build_commit_none_when_unset(ready_state, monkeypatch):
    monkeypatch.delenv("RAILWAY_GIT_COMMIT_SHA", raising=False)
    r = TestClient(app).get("/ready")
    assert r.status_code == 200
    assert r.json()["build_commit"] is None
