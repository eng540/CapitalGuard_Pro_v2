"""B3 (F-11): /ready must reflect AlertService thread health; /health unchanged.

Acceptance from the plan: stopping the monitoring thread => /ready=503 with
a reason while /health stays 200; normal state => /ready=200.
"""
import pytest
from unittest.mock import MagicMock

pytest.importorskip("fastapi.testclient", reason="FastAPI test client")
from fastapi.testclient import TestClient

from capitalguard.interfaces.api import main as api_main
from capitalguard.interfaces.api.main import app


@pytest.fixture
def ready_state(monkeypatch):
    alert = MagicMock()
    alert.is_running.return_value = True
    alert.last_tick_age_seconds.return_value = 2.5
    alert.symbol_tick_ages.return_value = {"BTCUSDT:Futures": 2.5}
    alert.degraded_symbols.return_value = []
    alert.scalar_spot_trigger_count.return_value = 0  # known, successful empty Spot coverage
    alert.other_spot_trigger_count.return_value = 0
    for attr, value in {"ready": True, "ptb_app": MagicMock(), "services": {"alert_service": alert},
                        "runtime_status": "ready", "degraded_tasks": set()}.items():
        monkeypatch.setattr(app.state, attr, value, raising=False)
    monkeypatch.delenv("ALERT_SPOT_FEED_ENABLED", raising=False)
    # The blind tests below write _BLIND_FIRST_SEEN[0] directly; give
    # them fixture-owned clocks so a confirmed-blind stamp can never
    # leak into a later test (CI #8387: it added alert_feed_blind to
    # an unrelated /ready summary once the suite outlived the grace).
    monkeypatch.setattr(api_main, "_BLIND_FIRST_SEEN", [None])
    monkeypatch.setattr(api_main, "_BLIND_FIRST_SEEN_SPOT", [None])
    yield alert


def test_ready_200_when_thread_alive(ready_state):
    r = TestClient(app).get("/ready")
    assert r.status_code == 200
    checks = api_main._readiness_detail()[1]["checks"]
    assert checks["alert_service_thread"] is True
    assert checks["alert_last_tick_age_seconds"] == 2.5


def test_ready_503_with_reason_when_thread_dead(ready_state):
    ready_state.is_running.return_value = False
    client = TestClient(app)
    r = client.get("/ready")
    assert r.status_code == 503
    checks = api_main._readiness_detail()[1]["checks"]
    assert checks["alert_service_thread"] is False
    # /health is the Railway healthcheck and must NOT flap on thread state
    h = client.get("/health")
    assert h.status_code == 200


def test_ready_503_when_alert_service_missing(ready_state):
    app.state.services = {}
    r = TestClient(app).get("/ready")
    assert r.status_code == 503
    assert api_main._readiness_detail()[1]["checks"]["alert_service_thread"] is False


def test_alert_service_health_surface():
    from capitalguard.application.services.alert_service import AlertService

    svc = AlertService.__new__(AlertService)
    svc._bg_thread = None
    svc._last_tick_at = None
    assert svc.is_running() is False
    assert svc.last_tick_age_seconds() is None


def test_ready_503_when_feed_blind_after_grace(ready_state, monkeypatch):
    """Active triggers in the index but no symbol has ticked, after the startup grace: /ready must be red."""
    import capitalguard.interfaces.api.main as main_mod
    ready_state.symbol_tick_ages.return_value = {}
    ready_state.active_trigger_count.return_value = 3
    monkeypatch.setattr(main_mod, "_BOOT_MONO", main_mod.time.monotonic() - 1000)
    main_mod._BLIND_FIRST_SEEN[0] = main_mod.time.monotonic() - 120  # blind condition already held past the debounce
    r = TestClient(app).get("/ready")
    assert r.status_code == 503
    assert api_main._readiness_detail()[1]["checks"]["alert_feed_blind"] is True


def test_ready_green_during_startup_grace_or_without_triggers(ready_state, monkeypatch):
    import capitalguard.interfaces.api.main as main_mod
    ready_state.symbol_tick_ages.return_value = {}
    ready_state.active_trigger_count.return_value = 3
    monkeypatch.setattr(main_mod, "_BOOT_MONO", main_mod.time.monotonic())  # inside grace
    main_mod._BLIND_FIRST_SEEN[0] = None
    assert TestClient(app).get("/ready").status_code == 200
    monkeypatch.setattr(main_mod, "_BOOT_MONO", main_mod.time.monotonic() - 1000)
    ready_state.active_trigger_count.return_value = 0  # nothing to watch
    assert TestClient(app).get("/ready").status_code == 200


def test_ready_feed_blind_needs_two_spaced_observations(ready_state, monkeypatch):
    import capitalguard.interfaces.api.main as main_mod
    ready_state.symbol_tick_ages.return_value = {}
    ready_state.active_trigger_count.return_value = 3
    monkeypatch.setattr(main_mod, "_BOOT_MONO", main_mod.time.monotonic() - 1000)
    main_mod._BLIND_FIRST_SEEN[0] = None
    assert TestClient(app).get("/ready").status_code == 200  # first sighting only starts the clock
    main_mod._BLIND_FIRST_SEEN[0] = main_mod.time.monotonic() - 61
    assert TestClient(app).get("/ready").status_code == 503
    ready_state.symbol_tick_ages.return_value = {"BTCUSDT:Futures": 1.0}
    assert TestClient(app).get("/ready").status_code == 200  # a tick clears it
    assert main_mod._BLIND_FIRST_SEEN[0] is None


def test_ready_green_with_symbols_and_triggers(ready_state, monkeypatch):
    import capitalguard.interfaces.api.main as main_mod
    ready_state.active_trigger_count.return_value = 3
    monkeypatch.setattr(main_mod, "_BOOT_MONO", main_mod.time.monotonic() - 1000)
    assert TestClient(app).get("/ready").status_code == 200
