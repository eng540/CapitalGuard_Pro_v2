"""Webapp command endpoints: only RecommendationValidationError text reaches
the client; bare KeyError/ValueError/RuntimeError become static (SECRET probes)."""
import logging
import types

import pytest

from capitalguard.application.services.creation_service import RecommendationValidationError
from capitalguard.interfaces.api.routers import webapp

SECRET = "s3cr3t-webapp-validation-DO-NOT-LEAK-9a8b"


@pytest.mark.parametrize("exc", [ValueError(SECRET), KeyError(SECRET), RuntimeError(SECRET)])
def test_helper_bare_exceptions_are_static(exc, caplog):
    with caplog.at_level(logging.DEBUG):
        msg = webapp._safe_validation_message(exc)
    assert msg == "Invalid recommendation request"
    assert SECRET not in msg
    for r in caplog.records:
        assert SECRET not in r.getMessage() and r.exc_info is None


def test_helper_domain_error_text_preserved():
    assert webapp._safe_validation_message(RecommendationValidationError("LONG SL must be < Entry.")) == "LONG SL must be < Entry."


def test_service_validators_raise_domain_class():
    from capitalguard.application.services.creation_service import CreationService
    from decimal import Decimal
    with pytest.raises(RecommendationValidationError):
        CreationService.__new__(CreationService)._validate_recommendation_data("LONG", Decimal("10"), Decimal("11"), [{"price": Decimal("12"), "close_percent": 100}])


def _payload():
    return types.SimpleNamespace(
        asset="BTCUSDT", side="LONG", market="Futures", order_type="LIMIT", entry=10, stop_loss=9,
        targets_raw="12", leverage=1, notes="", channel_ids=[], idempotency_key="k" * 20)


@pytest.mark.asyncio
@pytest.mark.parametrize("raising", [ValueError(SECRET), KeyError(SECRET), RuntimeError(SECRET)])
async def test_preview_endpoint_bare_exception_static(monkeypatch, raising):
    class Svc:
        async def preview_recommendation_async(self, **k):
            raise raising

    monkeypatch.setattr(webapp, "resolve_webapp_actor", lambda p, r: 1)
    monkeypatch.setattr(webapp, "session_scope", lambda: __import__("contextlib").nullcontext(object()))
    req = types.SimpleNamespace(app=types.SimpleNamespace(state=types.SimpleNamespace(services={"creation_service": Svc()})))
    fn = [r for r in webapp.router.routes if r.path.endswith("/recommendations/preview")][0].endpoint
    res = await fn(_payload(), req)
    assert res["error"]["code"] == "VALIDATION_ERROR"
    assert SECRET not in str(res)
    assert res["error"]["message"] == "Invalid recommendation request"


@pytest.mark.asyncio
async def test_preview_endpoint_domain_error_text_kept(monkeypatch):
    class Svc:
        async def preview_recommendation_async(self, **k):
            raise RecommendationValidationError("Entry and SL cannot be equal.")

    monkeypatch.setattr(webapp, "resolve_webapp_actor", lambda p, r: 1)
    monkeypatch.setattr(webapp, "session_scope", lambda: __import__("contextlib").nullcontext(object()))
    req = types.SimpleNamespace(app=types.SimpleNamespace(state=types.SimpleNamespace(services={"creation_service": Svc()})))
    fn = [r for r in webapp.router.routes if r.path.endswith("/recommendations/preview")][0].endpoint
    res = await fn(_payload(), req)
    assert res["error"]["message"] == "Entry and SL cannot be equal."
