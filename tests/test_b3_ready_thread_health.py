"""B3 (F-11): /ready must reflect AlertService thread health; /health unchanged.

Acceptance from the plan: stopping the monitoring thread => /ready=503 with
a reason while /health stays 200; normal state => /ready=200.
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


def test_ready_200_when_thread_alive(ready_state):
    r = TestClient(app).get("/ready")
    assert r.status_code == 200
    checks = r.json()["checks"]
    assert checks["alert_service_thread"] is True
    assert checks["alert_last_tick_age_seconds"] == 2.5


def test_ready_503_with_reason_when_thread_dead(ready_state):
    ready_state.is_running.return_value = False
    client = TestClient(app)
    r = client.get("/ready")
    assert r.status_code == 503
    checks = r.json()["detail"]["checks"]
    assert checks["alert_service_thread"] is False
    # /health is the Railway healthcheck and must NOT flap on thread state
    h = client.get("/health")
    assert h.status_code == 200


def test_ready_503_when_alert_service_missing(ready_state):
    app.state.services = {}
    r = TestClient(app).get("/ready")
    assert r.status_code == 503
    assert r.json()["detail"]["checks"]["alert_service_thread"] is False


def test_alert_service_health_surface():
    from capitalguard.application.services.alert_service import AlertService

    svc = AlertService.__new__(AlertService)
    svc._bg_thread = None
    svc._last_tick_at = None
    assert svc.is_running() is False
    assert svc.last_tick_age_seconds() is None
