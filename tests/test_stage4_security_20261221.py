"""Stage 4.3 security quick wins (Core): public /ready is a summary only,
full readiness detail stays behind the diagnostics guard, and default
protective headers are present without breaking Telegram framing."""
from unittest.mock import MagicMock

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
        "ptb_persistence_backend": "postgresql",
    }.items():
        monkeypatch.setattr(app.state, attr, value, raising=False)
    monkeypatch.delenv("ALERT_SPOT_FEED_ENABLED", raising=False)
    monkeypatch.setattr(api_main, "_ai_service_status", lambda: ("ok", 1.0))
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "a" * 40)
    return alert


def test_public_ready_is_summary_only(ready_state):
    r = TestClient(app).get("/ready")
    assert r.status_code == 200
    # ptb_persistence_backend is the one added coarse enum: it proves
    # which PTB store is live (redis/postgresql) with no connection
    # detail; everything else stays internal.
    assert r.json() == {
        "status": "ok", "ai_service": "ok", "build_commit": "a" * 40,
        "build_commit_state": "declared",
        "ptb_persistence_backend": "postgresql",
    }
    assert "checks" not in r.text and "BTCUSDT" not in r.text
    assert "alert_stream" not in r.text and "runtime_status" not in r.text


def test_public_ready_503_is_summary_only(ready_state):
    # Direct assignment: the fixture's monkeypatch already owns restoration
    # of these attrs; re-setting them via monkeypatch double-deletes at
    # teardown and leaks the fixture env var into later tests.
    app.state.ready = False
    app.state.runtime_status = "starting"
    r = TestClient(app).get("/ready")
    assert r.status_code == 503
    # detail.build_commit is preserved for the guarded-deploy reader.
    # The 503 summary adds failed_checks (fixed names only, no values).
    assert r.json() == {"detail": {
        "status": "not_ready", "ai_service": "ok", "build_commit": "a" * 40,
        "build_commit_state": "declared",
        "ptb_persistence_backend": "postgresql",
        "failed_checks": ["startup_complete"],
    }}
    assert '"checks":' not in r.text


def test_readiness_detail_keeps_full_checks_internally(ready_state):
    ready, detail = api_main._readiness_detail()
    assert ready is True
    assert detail["checks"]["alert_service_thread"] is True
    assert detail["runtime_status"] == "ready"
    assert detail["build_commit_state"] == "declared"


def test_internal_ready_detail_requires_diagnostics_guard(ready_state, monkeypatch):
    # No key configured -> fail closed, never the detail.
    monkeypatch.setattr(api_main.settings, "ALERT_DIAG_KEY", None, raising=False)
    r = TestClient(app, client=("127.0.0.1", 50000)).get("/internal/ready")
    assert r.status_code == 503
    assert "checks" not in r.text


def test_internal_ready_detail_with_guard(ready_state, monkeypatch):
    key = "k" * 40
    monkeypatch.setattr(api_main.settings, "ALERT_DIAG_KEY", key, raising=False)
    client = TestClient(app, client=("127.0.0.1", 50000))
    assert client.get("/internal/ready").status_code == 401
    r = client.get("/internal/ready", headers={"Authorization": f"Bearer {key}"})
    assert r.status_code == 200
    assert r.json()["checks"]["alert_service_thread"] is True
    # A forwarding header means it is not an in-container caller.
    forwarded = client.get(
        "/internal/ready",
        headers={"Authorization": f"Bearer {key}", "X-Forwarded-For": "203.0.113.1"},
    )
    assert forwarded.status_code == 403


def test_core_default_security_headers_and_telegram_framing(ready_state):
    r = TestClient(app).get("/ready", headers={"X-Forwarded-Proto": "https"})
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert "camera=()" in r.headers["permissions-policy"]
    assert r.headers["strict-transport-security"].startswith("max-age=31536000")
    assert "x-frame-options" not in r.headers
    assert r.headers["cache-control"] == "no-store"


def test_core_html_frame_ancestors_allow_telegram(ready_state, monkeypatch):
    monkeypatch.setattr(api_main.settings, "TELEGRAM_WEB_APP_URL", "https://approved-web.invalid")
    r = TestClient(app).get("/new")
    assert r.status_code == 200
    csp = r.headers["content-security-policy"]
    assert "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org" in csp
    assert "x-frame-options" not in r.headers


def test_paper_breakout_armed_not_read_from_public_ready():
    from pathlib import Path

    paper = Path(api_main.__file__).with_name("static").joinpath("paper_breakout.js").read_text(encoding="utf-8")
    assert "native_spot_sequence_armed" not in paper
    assert "paper_breakout_armed" in paper
    assert "/api/webapp/channels?initData=" in paper
