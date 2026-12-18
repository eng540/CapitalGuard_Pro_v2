"""No-network policy tests: the HTTP hold executes before identity/auth and the writer."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from capitalguard.config import Settings
from capitalguard.interfaces.api.routers import webapp


def test_web_hold_defaults_to_closed(monkeypatch):
    monkeypatch.delenv("WEB_RECOMMENDATION_CREATION_ENABLED", raising=False)
    assert Settings(_env_file=None).WEB_RECOMMENDATION_CREATION_ENABLED is False


@pytest.mark.parametrize("path", ["recommendations/preview", "recommendations/confirm", "create"])
@pytest.mark.parametrize("surface", ["web-service", "direct-mini-app"])
def test_disabled_web_boundary_never_resolves_actor_or_writes(monkeypatch, path, surface):
    monkeypatch.setattr(webapp.settings, "WEB_RECOMMENDATION_CREATION_ENABLED", False)
    monkeypatch.setattr(webapp.settings, "API_KEY", "fixture-service-key")
    resolve_actor = Mock(side_effect=AssertionError("the hold must run before actor resolution"))
    read_context = Mock(side_effect=AssertionError("no database or outbox interaction expected"))
    preview = AsyncMock(side_effect=AssertionError("preview handler reached"))
    confirm = AsyncMock(side_effect=AssertionError("confirmation writer reached"))
    monkeypatch.setattr(webapp, "resolve_webapp_actor", resolve_actor)
    monkeypatch.setattr(webapp, "session_scope", read_context)
    monkeypatch.setattr(webapp.WebCommandService, "confirm_analyst_recommendation", confirm)
    app = FastAPI()
    app.state.services = {"creation_service": SimpleNamespace(preview_recommendation_async=preview)}
    app.include_router(webapp.router)
    payload = {"asset": "BTCUSDT", "side": "LONG", "market": "Futures", "order_type": "LIMIT",
               "entry": 100, "stop_loss": 90, "targets_raw": "110@100", "channel_ids": [-1201],
               "preview_token": "previous-review-fixture"}
    if path == "create":
        payload["targets"] = payload["targets_raw"]
    if surface == "direct-mini-app":
        payload["initData"] = "synthetic-launch-only"
    else:
        payload["actor_telegram_id"] = 2201
    with TestClient(app) as client:
        response = client.post(f"/api/webapp/{path}", json=payload)
        assert response.status_code == 503, response.text
        assert response.headers["Cache-Control"] == "no-store"
        assert "متوقف مؤقتاً" in response.json()["detail"]
        read = client.get("/api/webapp/recommendations/assets?market=Spot",
                          headers={"Authorization": "Bearer fixture-service-key"})
        assert read.status_code == 200 and read.json()["ok"] is True
    resolve_actor.assert_not_called()
    read_context.assert_not_called()
    preview.assert_not_awaited()
    confirm.assert_not_awaited()
