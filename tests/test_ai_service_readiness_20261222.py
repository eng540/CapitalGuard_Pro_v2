"""CG-A09: ai-service degradation is an announced readiness signal.

The public /ready summary carries only the coarse enum
(ok/degraded/unconfigured/unknown); no URL, host, provider, or error text is
disclosed. A proven degradation turns /ready red while /health (the Railway
healthcheck) stays unchanged, so a reader outage never restart-loops Core.
"""
import time
from unittest.mock import MagicMock

import httpx
import pytest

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
    alert.scalar_spot_trigger_count.return_value = 0
    alert.other_spot_trigger_count.return_value = 0
    for attr, value in {
        "ready": True, "ptb_app": MagicMock(),
        "services": {"alert_service": alert},
        "runtime_status": "ready", "degraded_tasks": set(),
    }.items():
        monkeypatch.setattr(app.state, attr, value, raising=False)
    monkeypatch.delenv("ALERT_SPOT_FEED_ENABLED", raising=False)
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "a" * 40)
    return alert


def _pin_cache(monkeypatch, status, age_seconds=1.0):
    monkeypatch.setattr(api_main, "_AI_SERVICE_CACHE", {
        "status": status,
        "at": time.monotonic() - age_seconds,
        "running_since": None,
    })


# --- probe URL derivation -------------------------------------------------

def test_probe_url_is_origin_ready(monkeypatch):
    monkeypatch.setenv("AI_SERVICE_URL", "http://ai-service:8001/ai/parse")
    assert api_main._ai_service_probe_url() == "http://ai-service:8001/ready"


def test_probe_url_unset_is_none_and_invalid_is_empty(monkeypatch):
    monkeypatch.delenv("AI_SERVICE_URL", raising=False)
    monkeypatch.setattr(api_main.settings, "AI_SERVICE_URL", None)
    assert api_main._ai_service_probe_url() is None
    monkeypatch.setenv("AI_SERVICE_URL", "not a url")
    assert api_main._ai_service_probe_url() == ""
    monkeypatch.setenv("AI_SERVICE_URL", "ftp://ai-service/ai/parse")
    assert api_main._ai_service_probe_url() == ""


# --- one bounded probe ------------------------------------------------------

def test_probe_ok_only_on_200_status_ok(monkeypatch):
    seen = {}
    monkeypatch.setenv("AI_SERVICE_SHARED_SECRET", "s" * 40)
    monkeypatch.setattr(
        httpx, "get",
        lambda url, timeout, headers=None: seen.update(headers or {}) or httpx.Response(200, json={"status": "ok"}),
    )
    assert api_main._probe_ai_service("http://ai-service:8001/ready") == "ok"
    assert seen == {"X-AI-Service-Key": "s" * 40}
    monkeypatch.setattr(
        httpx, "get",
        lambda url, timeout, headers=None: httpx.Response(200, json={"status": "ok"}),
    )
    assert api_main._probe_ai_service("http://ai-service:8001/ready") == "ok"


@pytest.mark.parametrize("response", [
    httpx.Response(503, json={"status": "ok"}),
    httpx.Response(200, json={"status": "degraded"}),
    httpx.Response(200, text="not json"),
])
def test_probe_degraded_on_bad_answer(monkeypatch, response):
    monkeypatch.setattr(httpx, "get", lambda url, timeout, headers=None: response)
    assert api_main._probe_ai_service("http://ai-service:8001/ready") == "degraded"


def test_probe_degraded_on_transport_error(monkeypatch):
    def boom(url, timeout, headers=None):
        raise httpx.ConnectError("refused", request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", boom)
    assert api_main._probe_ai_service("http://ai-service:8001/ready") == "degraded"


def test_refresh_unconfigured_and_invalid(monkeypatch):
    _pin_cache(monkeypatch, "unknown")
    monkeypatch.delenv("AI_SERVICE_URL", raising=False)
    monkeypatch.setattr(api_main.settings, "AI_SERVICE_URL", None)
    api_main._refresh_ai_service_status()
    assert api_main._AI_SERVICE_CACHE["status"] == "unconfigured"
    monkeypatch.setenv("AI_SERVICE_URL", "://broken")
    api_main._refresh_ai_service_status()
    assert api_main._AI_SERVICE_CACHE["status"] == "degraded"


# --- readiness wiring --------------------------------------------------------

def test_public_ready_announces_ok(ready_state, monkeypatch):
    _pin_cache(monkeypatch, "ok")
    r = TestClient(app).get("/ready")
    assert r.status_code == 200
    assert r.json()["ai_service"] == "ok"
    assert r.json()["status"] == "ok"


def test_public_ready_red_when_ai_degraded_without_leaking(ready_state, monkeypatch):
    _pin_cache(monkeypatch, "degraded")
    monkeypatch.setenv("AI_SERVICE_URL", "http://ai-service:8001/ai/parse")
    r = TestClient(app).get("/ready")
    assert r.status_code == 503
    assert r.json()["detail"]["ai_service"] == "degraded"
    assert r.json()["detail"]["status"] == "not_ready"
    for leaked in ("ai-service", "8001", "http", '"checks":', "probe"):
        assert leaked not in r.text
    ready, detail = api_main._readiness_detail()
    assert ready is False
    assert detail["checks"]["ai_service_status"] == "degraded"
    assert detail["checks"]["ai_service_probe_age_seconds"] is not None


def test_health_unchanged_when_ai_degraded(ready_state, monkeypatch):
    _pin_cache(monkeypatch, "degraded")
    r = TestClient(app).get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


@pytest.mark.parametrize("status", ["unknown", "unconfigured"])
def test_unknown_and_unconfigured_announced_not_red(ready_state, monkeypatch, status):
    _pin_cache(monkeypatch, status)
    r = TestClient(app).get("/ready")
    assert r.status_code == 200
    assert r.json()["ai_service"] == status


def test_status_never_blocks_and_refreshes_when_stale(monkeypatch):
    _pin_cache(monkeypatch, "ok", age_seconds=api_main.AI_SERVICE_PROBE_CACHE_SECONDS + 5)
    started = []
    monkeypatch.setattr(
        "threading.Thread", lambda **kw: started.append(kw) or MagicMock()
    )
    status, age = api_main._ai_service_status()
    assert status == "ok"  # stale value served, refresh in background
    assert age is not None and age > api_main.AI_SERVICE_PROBE_CACHE_SECONDS
    assert len(started) == 1 and started[0]["name"] == "ai-service-probe"


def test_status_fresh_cache_does_not_refresh(monkeypatch):
    _pin_cache(monkeypatch, "ok", age_seconds=1.0)
    started = []
    monkeypatch.setattr(
        "threading.Thread", lambda **kw: started.append(kw) or MagicMock()
    )
    assert api_main._ai_service_status()[0] == "ok"
    assert started == []


def test_probe_url_falls_back_to_settings_dotenv_value(monkeypatch):
    monkeypatch.delenv("AI_SERVICE_URL", raising=False)
    monkeypatch.setattr(api_main.settings, "AI_SERVICE_URL", "http://ai-service:8001/ai/parse")
    assert api_main._ai_service_probe_url() == "http://ai-service:8001/ready"
    # Process env wins over the Settings value.
    monkeypatch.setenv("AI_SERVICE_URL", "http://other:9000/ai/parse")
    assert api_main._ai_service_probe_url() == "http://other:9000/ready"
