import os

import pytest
from fastapi.testclient import TestClient

# Keep import-time configuration deterministic. Startup is intentionally not
# entered in these unit smoke tests because Redis/Telegram are external deps.
os.environ.setdefault("DATABASE_URL", "sqlite:///./test.db")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123:fake_token")
os.environ.setdefault("ENV", "test")

from capitalguard.interfaces.api import main as api_main
from capitalguard.interfaces.api.main import app


@pytest.fixture
def client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


def test_root_endpoint(client: TestClient):
    response = client.get("/")
    assert response.status_code == 200
    assert "CapitalGuard API" in response.json()["message"]


def test_http_correlation_id_is_returned_and_invalid_values_are_replaced(client: TestClient):
    supplied = client.get("/", headers={"X-Request-ID": "request-2026.08.25"})
    assert supplied.status_code == 200
    assert supplied.headers["X-Request-ID"] == "request-2026.08.25"

    generated = client.get("/")
    assert generated.status_code == 200
    assert generated.headers["X-Request-ID"]
    assert len(generated.headers["X-Request-ID"]) == 32


def test_liveness_is_available_before_external_dependencies_start(client: TestClient):
    app.state.runtime_status = "starting"
    app.state.ready = False
    app.state.ptb_app = None
    app.state.services = None

    response = client.get("/live")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "runtime_status": "starting"}


def test_readiness_is_fail_closed_with_structured_dependency_state(client: TestClient, monkeypatch):
    # A previous ready request can have filled the cache; starting must still report unknown.
    monkeypatch.delenv("ALERT_SPOT_FEED_ENABLED", raising=False)
    # Exact-payload test: pin the fingerprint env so no leaked/ambient
    # RAILWAY_GIT_COMMIT_SHA can flip the "missing" expectation.
    monkeypatch.delenv("RAILWAY_GIT_COMMIT_SHA", raising=False)
    monkeypatch.setattr(api_main, "_STUCK_CACHE", {
        "value": 0, "left": 2, "dup_events": 0, "shadow_stuck": 1,
        "at": None, "running": True,
    })
    monkeypatch.setattr(api_main, "_ai_service_status", lambda: ("unknown", None))
    app.state.runtime_status = "starting"
    app.state.ready = False
    app.state.ptb_app = None
    app.state.services = None
    app.state.degraded_tasks = set()

    response = client.get("/ready")

    assert response.status_code == 503
    # Public /ready is a summary only (stage 4.3/4.4); full detail is internal.
    assert response.json()["detail"] == {
        "status": "not_ready", "ai_service": "unknown", "build_commit": None,
        "build_commit_state": "missing", "ptb_persistence_backend": None,
        "failed_checks": ["startup_complete", "telegram", "services",
                          "alert_service_thread",
                          "alert_scalar_spot_degradation"],
    }
    assert api_main._readiness_detail()[1] == {
        "status": "not_ready",
        "runtime_status": "starting",
        "build_commit": None,
        "build_commit_state": "missing",
        "checks": {
            "startup_complete": False,
            "telegram": False,
            "services": False,
            "background_tasks": [],
            "alert_service_thread": False,
            "alert_last_tick_age_seconds": None,
            "alert_stream": "binance-um-futures-aggtrade",
            "alert_symbols_watched": 0,
            "alert_degraded_symbols": 0,
            "alert_feed_blind": True,
            "alert_scalar_spot_feed_enabled": False,
            "alert_scalar_spot_triggers_without_feed": None,
            "alert_other_spot_triggers_without_feed": None,
            "alert_scalar_spot_degradation": "COVERAGE_UNVERIFIABLE",
            "alert_scalar_spot_reconciliation_held": 0,
            "historical_stuck_receipts": None,
            "historical_ai_left_receipts": None,
            "duplicate_trade_events_7d": None,
            "stuck_shadow_recommendations": None,
            "plan_meter_lock_timeouts": 0,
            "ai_service_status": "unknown",
            "ai_service_probe_age_seconds": None,
            "ptb_persistence_backend": None,
        },
        "failed_checks": ["startup_complete", "telegram", "services",
                          "alert_service_thread",
                          "alert_scalar_spot_degradation"],
    }


def test_health_is_fail_closed_before_startup(client: TestClient, monkeypatch):
    monkeypatch.delenv("RAILWAY_GIT_COMMIT_SHA", raising=False)
    app.state.ready = False
    app.state.ptb_app = None
    app.state.services = None

    response = client.get("/health")

    assert response.status_code == 503
    assert response.json()["detail"] == {
        "status": "not_ready",
        "detail": "Service is not ready",
        "build_commit": None,
        "build_commit_state": "missing",
    }


def test_metrics_record_safe_route_templates_and_exclude_metrics_scrapes(client: TestClient):
    app.state.ready = False
    app.state.ptb_app = None
    app.state.services = None

    assert client.get("/health").status_code == 503
    metrics = client.get("/metrics")

    assert metrics.status_code == 200
    assert 'cg_http_requests_total{method="GET",route="/health",status="503"}' in metrics.text
    assert 'cg_http_request_latency_seconds_count{method="GET",route="/health",status="503"}' in metrics.text
    assert 'route="/metrics"' not in metrics.text


def test_v1_status_is_versioned_nonfinancial_and_fail_closed(client: TestClient, monkeypatch):
    from capitalguard.interfaces.api.routers.v1 import reset_status_rate_limiter

    reset_status_rate_limiter()
    monkeypatch.delenv("RAILWAY_GIT_COMMIT_SHA", raising=False)
    app.state.ready = False
    app.state.ptb_app = None
    app.state.services = None

    not_ready = client.get("/api/v1/status")
    assert not_ready.status_code == 503
    assert not_ready.json()["detail"] == {
        "status": "not_ready",
        "detail": "Service is not ready",
        "build_commit": None,
        "build_commit_state": "missing",
    }

    app.state.ready = True
    app.state.ptb_app = object()
    app.state.services = {"test_service": object()}
    ready = client.get("/api/v1/status")

    assert ready.status_code == 200
    assert ready.json() == {
        "api_version": "v1",
        "service": "capitalguard-core",
        "status": "ok",
        "commercial_mode": "noncommercial",
        "build_commit": None,
        "build_commit_state": "missing",
    }


def test_v1_status_rate_limit_is_scoped_to_public_metadata(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    from capitalguard.interfaces.api.routers import v1

    monkeypatch.setattr(v1, "STATUS_RATE_LIMIT_PER_MINUTE", 2)
    v1.reset_status_rate_limiter()
    app.state.ready = True
    app.state.ptb_app = object()
    app.state.services = {"test_service": object()}

    assert client.get("/api/v1/status").status_code == 200
    assert client.get("/api/v1/status").status_code == 200
    limited = client.get("/api/v1/status")

    assert limited.status_code == 429
    assert limited.headers["retry-after"]
    assert limited.json()["detail"] == "Public status rate limit exceeded"


def test_webapp_rejects_invalid_telegram_init_data(client: TestClient):
    response = client.get("/api/webapp/portfolio", params={"initData": "invalid"})

    # Invalid Telegram proof is refused, never a 200 with an error body:
    # identity rejection must not look like a successful read.
    assert response.status_code == 403


def test_webapp_verifies_telegram_session_through_an_authenticated_post(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    from capitalguard.config import settings
    from capitalguard.interfaces.api.routers import webapp

    monkeypatch.setattr(settings, "API_KEY", "core-service-test-key")
    monkeypatch.setattr(webapp, "validate_telegram_data", lambda init_data, bot_token: {"id": 123456})
    from contextlib import nullcontext

    monkeypatch.setattr(webapp, "independent_read_session", nullcontext)
    monkeypatch.setattr(webapp.UserRepository, "find_by_telegram_id", lambda *_: None)

    rejected = client.post("/api/webapp/telegram/verify", json={"init_data": "telegram-proof"})
    accepted = client.post(
        "/api/webapp/telegram/verify",
        headers={"Authorization": "Bearer core-service-test-key"},
        json={"init_data": "telegram-proof"},
    )

    assert rejected.status_code == 401
    assert accepted.status_code == 200
    assert accepted.json() == {"ok": True, "telegram_id": 123456, "role": "user"}


def test_telegram_webhook_rejects_missing_or_invalid_secret(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, "TELEGRAM_WEBHOOK_SECRET", "tg-webhook-test-secret")

    missing = client.post("/webhook/telegram", json={})
    invalid = client.post(
        "/webhook/telegram",
        headers={"X-Telegram-Bot-Api-Secret-Token": "wrong-secret"},
        json={},
    )

    assert missing.status_code == 403
    assert invalid.status_code == 403


def test_telegram_webhook_accepts_matching_secret_before_processing(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, "TELEGRAM_WEBHOOK_SECRET", "tg-webhook-test-secret")
    app.state.ptb_app = None

    response = client.post(
        "/webhook/telegram",
        headers={"X-Telegram-Bot-Api-Secret-Token": "tg-webhook-test-secret"},
        json={},
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_webhook_secret_validation_rejects_telegram_unallowed_characters():
    from capitalguard.interfaces.api.main import validate_telegram_webhook_secret

    with pytest.raises(RuntimeError, match="only A-Z"):
        validate_telegram_webhook_secret("invalid secret@value")


def test_webhook_secret_validation_accepts_telegram_character_contract():
    from capitalguard.interfaces.api.main import validate_telegram_webhook_secret

    assert validate_telegram_webhook_secret("tg_secret-2026_VALID") == "tg_secret-2026_VALID"


def test_core_read_model_requires_a_server_service_key(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, "API_KEY", "test-service-key")
    path = "/api/webapp/read-models/trader/123456"

    missing = client.get(path)
    rejected = client.get(path, headers={"Authorization": "Bearer wrong-key"})

    assert missing.status_code == 401
    assert rejected.status_code == 403


def test_owner_command_surface_requires_the_core_service_key(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, "API_KEY", "test-service-key")
    response = client.get("/api/webapp/owner/review-batches", params={"actor_telegram_id": 123456})

    assert response.status_code == 401


def test_manual_historical_binance_replay_is_retired(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, "API_KEY", "test-service-key")
    response = client.post("/api/webapp/owner/historical-signals/9/replay-binance", json={"actor_telegram_id": 123456, "signal_id": 9, "start": "2026-01-01T00:00:00Z", "end": "2026-01-01T01:00:00Z", "idempotency_key": "historical-replay-key-0001"})

    assert response.status_code == 410


def test_reviewed_batch_binance_replay_requires_the_core_service_key(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, "API_KEY", "test-service-key")
    response = client.post("/api/webapp/owner/review-batches/9/replay-binance", json={"actor_telegram_id": 123456, "batch_id": 9, "idempotency_key": "historical-batch-replay-key-0001"})

    assert response.status_code == 401


def test_reviewed_batch_binance_replay_rejects_path_body_mismatch(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, "API_KEY", "test-service-key")
    response = client.post(
        "/api/webapp/owner/review-batches/9/replay-binance",
        headers={"Authorization": "Bearer test-service-key"},
        json={"actor_telegram_id": 123456, "batch_id": 10, "idempotency_key": "historical-batch-replay-key-0001"},
    )

    assert response.status_code == 422


def test_operations_feed_requires_the_core_service_key(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, "API_KEY", "test-service-key")
    response = client.get("/api/webapp/owner/operations-feed", params={"actor_telegram_id": 123456})

    assert response.status_code == 401


def test_additional_read_models_require_the_core_service_key(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, "API_KEY", "test-service-key")

    assert client.get("/api/webapp/read-models/analysts").status_code == 401
    assert client.get("/api/webapp/read-models/trader/123456/recommendations").status_code == 401
    assert client.get("/api/webapp/read-models/trader/123456/recommendations/USR-000001/T-0001").status_code == 401
    assert client.get("/api/webapp/read-models/trader/123456/historical").status_code == 401



@pytest.mark.parametrize("state, enabled", [("open", True), ("restricted", False)])
def test_existing_historical_read_announces_the_same_channel_audit_gate(client, monkeypatch, state, enabled):
    """Owner control (open by default) drives the flag; the legacy
    CHANNEL_AUDIT_ENABLED env no longer blocks anyone silently."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    from capitalguard.config import settings
    from capitalguard.interfaces.api.routers import channel_audit, webapp

    monkeypatch.delenv("CHANNEL_AUDIT_ENABLED", raising=False)

    class PersistedPolicySession:
        """The database answer: policy rows read fresh on every gate."""
        def get(self, model, key, populate_existing=False):
            rows = {"channel_audit": state, "web_personal_reads": "open"}
            return SimpleNamespace(state=rows[key], reason="اختبار") if key in rows else None

    monkeypatch.setattr(settings, "API_KEY", "test-service-key")
    monkeypatch.setattr(webapp, "session_scope", lambda: nullcontext(PersistedPolicySession()))
    actor = SimpleNamespace(id=42, is_active=True, user_type="TRADER")
    monkeypatch.setattr(webapp, "_require_workspace_actor", lambda *_args, **_kwargs: actor)
    monkeypatch.setattr(webapp.HistoricalSignalQueryService, "search", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(channel_audit, "_require_workspace_actor", lambda *_args, **_kwargs: actor)
    monkeypatch.setattr(channel_audit, "public_audit_status", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(channel_audit, "independent_read_session",
                        lambda: nullcontext(PersistedPolicySession()))
    headers = {"Authorization": "Bearer test-service-key"}
    existing = client.get("/api/webapp/read-models/trader/123456/historical", headers=headers)
    assert existing.status_code == 200 and existing.json()["channel_audit_enabled"] is enabled
    # Fresh entry carries the owner's declared reason to the trader
    # screen when restricted, and none when open.
    assert existing.json()["channel_audit_restriction_reason"] == (None if enabled else "اختبار")
    if enabled:
        dedicated = client.get("/api/webapp/historical/channel-audit/public", params={"actor_telegram_id": 123456}, headers=headers)
        assert dedicated.status_code == 200 and dedicated.json() == {"audit": None}

def test_analyst_publication_status_requires_the_core_service_key(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, "API_KEY", "test-service-key")
    response = client.get(
        "/api/webapp/recommendations/AN-000001%2FR-0001/publication",
        params={"actor_telegram_id": 123456},
    )

    assert response.status_code == 401


def test_legacy_numeric_trade_action_is_retired(client: TestClient):
    response = client.post("/api/webapp/action")

    assert response.status_code == 410
    assert response.json()["detail"] == "Legacy trade action endpoint is retired"


def test_user_trade_command_rejects_actor_outside_trader_scope(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, "API_KEY", "test-service-key")
    response = client.post(
        "/api/webapp/read-models/trader/123456/recommendations/USR-000001%2FT-0001/commands/close",
        headers={"Authorization": "Bearer test-service-key"},
        json={"actor_telegram_id": 999999, "idempotency_key": "tg04-command-key"},
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "Command actor does not match the trader scope"


def test_r5_readiness_requires_the_core_service_key(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, "API_KEY", "test-service-key")

    assert client.get("/api/webapp/owner/r5-readiness?actor_telegram_id=123456").status_code == 401


def test_historical_quality_requires_the_core_service_key(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, "API_KEY", "test-service-key")
    response = client.get("/api/webapp/owner/historical-quality", params={"actor_telegram_id": 123456})

    assert response.status_code == 401


def test_removed_legacy_recommendations_surface_is_not_accidentally_reintroduced(client: TestClient):
    response = client.get("/recommendations")
    assert response.status_code == 404


def test_historical_intake_surface_requires_core_service_key(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, "API_KEY", "test-service-key")
    payload = {
        "actor_telegram_id": 123456,
        "source_kind": "MANUAL_ADMIN_IMPORT",
        "input_mode": "PASTE",
        "items": [{"item_key": "one", "raw_text": "#BTCUSDT LONG Entry 100 SL 95 TP1 105"}],
    }
    create = client.post("/api/webapp/historical/intake", json=payload)
    listing = client.get("/api/webapp/historical/intake", params={"actor_telegram_id": 123456})
    detail = client.get("/api/webapp/historical/intake/1", params={"actor_telegram_id": 123456})

    assert create.status_code == 401
    assert listing.status_code == 401
    assert detail.status_code == 401


def test_historical_intake_rejects_empty_items_after_service_auth(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, "API_KEY", "test-service-key")
    response = client.post(
        "/api/webapp/historical/intake",
        headers={"Authorization": "Bearer test-service-key"},
        json={"actor_telegram_id": 123456, "source_kind": "MANUAL_ADMIN_IMPORT", "input_mode": "PASTE", "items": []},
    )

    assert response.status_code == 422
    assert "between 1 and 5000" in response.json()["detail"]


def test_ready_reports_plan_meter_lock_timeouts(client: TestClient, monkeypatch):
    from capitalguard.application.services import entitlement_service

    monkeypatch.setattr(entitlement_service, "METER_LOCK_TIMEOUTS", 3)
    app.state.runtime_status = "starting"
    app.state.ready = False
    app.state.ptb_app = None
    app.state.services = None
    app.state.degraded_tasks = set()
    assert api_main._readiness_detail()[1]["checks"]["plan_meter_lock_timeouts"] == 3


@pytest.mark.parametrize('remaining', [0, 1, 2])
@pytest.mark.parametrize('other_remaining', [0, 2])
def test_ready_scalar_spot_coverage_is_separate_from_native_recorder(client, monkeypatch, remaining, other_remaining):
    from types import SimpleNamespace as NS

    monkeypatch.delenv('ALERT_SPOT_FEED_ENABLED', raising=False)
    monkeypatch.setattr(app.state, 'ready', True, raising=False)
    monkeypatch.setattr(app.state, 'runtime_status', 'ready', raising=False)
    monkeypatch.setattr(app.state, 'ptb_app', object(), raising=False)
    monkeypatch.setattr(app.state, 'degraded_tasks', set(), raising=False)
    monkeypatch.setattr(api_main, '_stuck_receipt_count', lambda: 0)
    alert = NS(is_running=lambda: True, last_tick_age_seconds=lambda: 0.1,
               degraded_symbols=lambda: [], symbol_tick_ages=lambda: {'BTCUSDT:Futures': 0.1},
               active_trigger_count=lambda *_: 4, scalar_spot_trigger_count=lambda: remaining,
               other_spot_trigger_count=lambda: other_remaining)
    native = NS(diagnostics=lambda: {'native_spot_writer_status': 'recording'})
    monkeypatch.setattr(app.state, 'services', {'alert_service': alert, 'native_spot_evidence_owner': native}, raising=False)
    response = client.get('/ready')
    degraded = bool(remaining or other_remaining)
    assert response.status_code == (503 if degraded else 200)
    checks = api_main._readiness_detail()[1]['checks']
    assert checks['alert_feed_blind'] is degraded
    assert checks['alert_scalar_spot_degradation'] == ('FEED_DISABLED_WITH_OPEN_RECOMMENDATIONS' if degraded else None)
    assert checks['alert_other_spot_triggers_without_feed'] == other_remaining
    assert checks['native_spot_writer_status'] == 'recording'
    assert checks['alert_scalar_spot_feed_enabled'] is False
    assert checks['alert_scalar_spot_triggers_without_feed'] == remaining
    assert 'BTCUSDT' not in response.text


@pytest.mark.parametrize('reader', ['missing_service', 'missing_reader', 'raised', 'invalid'])
def test_ready_fails_closed_when_scalar_spot_coverage_is_unknown(client, monkeypatch, reader):
    from types import SimpleNamespace as NS

    def raised():
        raise RuntimeError('unexpected coverage read failure')

    monkeypatch.delenv('ALERT_SPOT_FEED_ENABLED', raising=False)
    monkeypatch.setattr(api_main, '_stuck_receipt_count', lambda: 0)
    service = NS(is_running=lambda: True, last_tick_age_seconds=lambda: 0.1,
                 degraded_symbols=lambda: [], symbol_tick_ages=lambda: {'BTCUSDT:Futures': 0.1},
                 active_trigger_count=lambda *_: 4)
    if reader == 'raised':
        service.scalar_spot_trigger_count = raised
    elif reader == 'invalid':
        service.scalar_spot_trigger_count = lambda: False  # bool is not a verified row count
    for attr, value in {'ready': True, 'runtime_status': 'ready', 'ptb_app': object(), 'degraded_tasks': set(),
                        'services': {'alert_service': None if reader == 'missing_service' else service}}.items():
        monkeypatch.setattr(app.state, attr, value, raising=False)
    response = client.get('/ready')
    assert response.status_code == 503
    checks = api_main._readiness_detail()[1]['checks']
    assert checks['alert_feed_blind'] is True
    assert checks['alert_scalar_spot_degradation'] == 'COVERAGE_UNVERIFIABLE'
    assert checks['alert_scalar_spot_triggers_without_feed'] is None
    assert 'unexpected coverage read failure' not in response.text


@pytest.mark.parametrize('scalar_held,other_held', [(1, 0), (0, 1), (0, None)])
def test_ready_stays_red_when_enabled_spot_has_cutover_holds(client, monkeypatch, scalar_held, other_held):
    from types import SimpleNamespace as NS

    monkeypatch.setenv('ALERT_SPOT_FEED_ENABLED', '1')
    monkeypatch.setattr(api_main, '_stuck_receipt_count', lambda: 0)
    alert = NS(is_running=lambda: True, last_tick_age_seconds=lambda: 0.1,
               degraded_symbols=list, symbol_tick_ages=lambda: {'BTCUSDT:Futures': 0.1, 'BTCUSDT:Spot': 0.1},
               active_trigger_count=lambda *_: 2, scalar_spot_trigger_count=lambda: 1, other_spot_trigger_count=lambda: 1,
               scalar_spot_reconciliation_held_count=lambda: scalar_held, other_spot_cutover_held_count=lambda: other_held,
               active_triggers={})
    for attr, value in {'ready': True, 'runtime_status': 'ready', 'ptb_app': object(), 'degraded_tasks': set(),
                        'services': {'alert_service': alert}}.items():
        monkeypatch.setattr(app.state, attr, value, raising=False)
    response = client.get('/ready')
    assert response.status_code == 503
    checks = api_main._readiness_detail()[1]['checks']
    assert checks['alert_scalar_spot_feed_enabled'] is True
    assert checks['alert_scalar_spot_triggers_without_feed'] == 0
    assert checks['alert_scalar_spot_reconciliation_held'] == scalar_held
    assert checks['alert_other_spot_cutover_held'] == other_held
    assert checks['alert_scalar_spot_degradation'] == (
        'COVERAGE_UNVERIFIABLE' if other_held is None else 'ORDERED_SPOT_RECONCILIATION_PENDING')
    assert 'BTCUSDT' not in response.text


def test_ready_missing_runtime_status_is_a_structured_503_not_a_500(client, monkeypatch):
    from types import SimpleNamespace as NS

    monkeypatch.delenv('ALERT_SPOT_FEED_ENABLED', raising=False)
    monkeypatch.delattr(app.state, 'runtime_status', raising=False)
    alert = NS(is_running=lambda: True, last_tick_age_seconds=lambda: 0.1, degraded_symbols=list,
               symbol_tick_ages=lambda: {'BTCUSDT:Futures': 0.1}, scalar_spot_trigger_count=lambda: 0,
               other_spot_trigger_count=lambda: 0)
    for attr, value in {'ready': True, 'ptb_app': object(), 'degraded_tasks': set(),
                        'services': {'alert_service': alert}}.items():
        monkeypatch.setattr(app.state, attr, value, raising=False)
    response = client.get('/ready')
    assert response.status_code == 503
    detail = api_main._readiness_detail()[1]
    assert detail['runtime_status'] == 'unknown'
    assert detail['checks']['startup_complete'] is False
    assert detail['checks']['alert_service_thread'] is True
