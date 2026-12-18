"""Webapp command endpoints: only RecommendationValidationError text reaches
the client; bare KeyError/ValueError/RuntimeError become static (SECRET probes)."""
import logging
import types

import pytest
from tests.venue_symbol_fixture import fixture_venue_catalog

from tests.reviewed_creation_fixture import persist_reviewed_fixture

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
    return webapp.AnalystRecommendationConfirm(
        asset="BTCUSDT", side="LONG", market="Futures", order_type="LIMIT", entry=10, stop_loss=9,
        targets_raw="12", leverage="1", notes="", channel_ids=[], idempotency_key="k" * 20, preview_token="test-preview")


@pytest.mark.asyncio
@pytest.mark.parametrize("raising", [ValueError(SECRET), KeyError(SECRET), RuntimeError(SECRET)])
async def test_preview_endpoint_bare_exception_static(monkeypatch, raising):
    class Svc:
        market_data_service = fixture_venue_catalog()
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
        market_data_service = fixture_venue_catalog()
        async def preview_recommendation_async(self, **k):
            raise RecommendationValidationError("Entry and SL cannot be equal.")

    monkeypatch.setattr(webapp, "resolve_webapp_actor", lambda p, r: 1)
    monkeypatch.setattr(webapp, "session_scope", lambda: __import__("contextlib").nullcontext(object()))
    req = types.SimpleNamespace(app=types.SimpleNamespace(state=types.SimpleNamespace(services={"creation_service": Svc()})))
    fn = [r for r in webapp.router.routes if r.path.endswith("/recommendations/preview")][0].endpoint
    res = await fn(_payload(), req)
    assert res["error"]["message"] == "Entry and SL cannot be equal."


# --- REVISE-small delta: all 3 endpoints x 3 exception types; every validator
# raise site produces the domain class (prevents silent UX regression) ---

import contextlib
from decimal import Decimal


def _endpoint(suffix):
    return [r for r in webapp.router.routes if r.path.endswith(suffix)][0].endpoint


def _req(svc):
    return types.SimpleNamespace(app=types.SimpleNamespace(
        state=types.SimpleNamespace(services={"creation_service": svc})))


@pytest.mark.asyncio
@pytest.mark.parametrize("raising", [ValueError(SECRET), KeyError(SECRET), RuntimeError(SECRET)])
@pytest.mark.parametrize("which", ["preview", "confirm", "create"])
async def test_all_three_endpoints_bare_exception_static(monkeypatch, which, raising, caplog):
    from fastapi import Response

    class Svc:
        market_data_service = fixture_venue_catalog()
        async def preview_recommendation_async(self, **k):
            raise raising

    async def boom_confirm(self, *a, **k):
        raise raising

    monkeypatch.setattr(webapp, "resolve_webapp_actor", lambda p, r: 1)
    monkeypatch.setattr(webapp, "session_scope", lambda: contextlib.nullcontext(object()))
    monkeypatch.setattr(webapp.WebCommandService, "confirm_analyst_recommendation", boom_confirm)
    req = _req(Svc())
    with caplog.at_level(logging.DEBUG):
        if which == "preview":
            res = await _endpoint("/recommendations/preview")(_payload(), req)
        elif which == "confirm":
            res = await _endpoint("/recommendations/confirm")(_payload(), req)
        else:
            res = await _endpoint("/create")(_payload(), req, Response())
    assert res["error"]["code"] == "VALIDATION_ERROR"
    assert res["error"]["message"] == "Invalid recommendation request"
    assert SECRET not in str(res)
    for r in caplog.records:
        assert SECRET not in r.getMessage() and r.exc_info is None


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["confirm", "create"])
async def test_confirm_create_domain_error_text_kept(monkeypatch, which):
    from fastapi import Response

    async def dom(self, *a, **k):
        raise RecommendationValidationError("LONG SL must be < Entry.")

    monkeypatch.setattr(webapp, "resolve_webapp_actor", lambda p, r: 1)
    monkeypatch.setattr(webapp, "session_scope", lambda: contextlib.nullcontext(object()))
    monkeypatch.setattr(webapp.WebCommandService, "confirm_analyst_recommendation", dom)
    req = _req(object())
    if which == "confirm":
        res = await _endpoint("/recommendations/confirm")(_payload(), req)
    else:
        res = await _endpoint("/create")(_payload(), req, Response())
    assert res["error"]["message"] == "LONG SL must be < Entry."


def _svc():
    from capitalguard.application.services.creation_service import CreationService
    return CreationService.__new__(CreationService)


D = Decimal
_T = lambda *p: [{"price": D(x), "close_percent": 100} for x in p]


@pytest.mark.parametrize("args", [
    ("LONG", None, D("9"), _T("12")),                 # entry/SL not positive finite
    ("LONG", D("10"), D("9"), []),                    # empty targets
    ("LONG", D("10"), D("9"), [{"price": D("0"), "close_percent": 100}]),  # target <= 0
    ("LONG", D("10"), D("11"), _T("12")),             # LONG SL >= entry
    ("LONG", D("10"), D("9"), _T("9")),               # LONG targets <= entry
    ("SHORT", D("10"), D("9"), _T("8")),              # SHORT SL <= entry
    ("SHORT", D("10"), D("11"), _T("11")),            # SHORT targets >= entry
    ("SIDEWAYS", D("10"), D("9"), _T("12")),          # bad side
    ("LONG", D("10"), D("10"), _T("12")),             # entry == SL (hits LONG SL rule first; L175 branch is unreachable)
])
def test_each_data_validator_branch_raises_domain_class(args):
    with pytest.raises(RecommendationValidationError):
        _svc()._validate_recommendation_data(*args)


@pytest.mark.parametrize("market,side", [("FOO", "LONG"), ("FUTURES", "UP"), ("SPOT", "SHORT")])
def test_market_side_validator_branches_raise_domain_class(market, side):
    from capitalguard.application.services.creation_service import _validate_market_and_side
    with pytest.raises(RecommendationValidationError):
        _validate_market_and_side(market, side)


def _patch_repos(monkeypatch, user, active_channels):
    from capitalguard.application.services import creation_service as cs

    class _Users:
        def __init__(self, s):
            pass

        def find_by_telegram_id(self, tid):
            return user

    class _Chans:
        def __init__(self, s):
            pass

        def list_by_analyst(self, uid, only_active=True):
            return [types.SimpleNamespace(telegram_channel_id=c) for c in active_channels]

    monkeypatch.setattr(cs, "UserRepository", _Users)
    monkeypatch.setattr(cs, "ChannelRepository", _Chans)


_KW = dict(asset="BTCUSDT", side="LONG", market="Futures", order_type="LIMIT",
           entry=10, stop_loss=9, targets=[{"price": 12}], target_channel_ids={-5})


@pytest.mark.asyncio
@pytest.mark.parametrize("fn", ["preview_recommendation_async", "create_and_publish_recommendation_async"])
async def test_service_non_analyst_raises_domain_class(monkeypatch, fn):
    _patch_repos(monkeypatch, None, [])
    with pytest.raises(RecommendationValidationError, match="Only analysts"):
        if fn == "create_and_publish_recommendation_async":
            await persist_reviewed_fixture(_svc(), "1", object(), **_KW)
        else:
            await getattr(_svc(), fn)("1", object(), **_KW)


@pytest.mark.asyncio
@pytest.mark.parametrize("fn", ["preview_recommendation_async", "create_and_publish_recommendation_async"])
async def test_service_inactive_channel_raises_domain_class(monkeypatch, fn):
    from capitalguard.application.services import creation_service as cs
    analyst = types.SimpleNamespace(id=1, user_type=cs.UserTypeEntity.ANALYST, is_active=True)
    _patch_repos(monkeypatch, analyst, [])
    with pytest.raises(RecommendationValidationError) as ei:
        if fn == "create_and_publish_recommendation_async":
            await persist_reviewed_fixture(_svc(), "1", object(), **_KW)
        else:
            await getattr(_svc(), fn)("1", object(), **_KW)
    assert "channels are not active" in str(ei.value)


@pytest.mark.asyncio
async def test_preview_endpoint_h2_stop_rejection_text_displayed(monkeypatch):
    """H2: the wrong-side STOP_MARKET rejection text must reach the web client unchanged."""
    H2_TEXT = "سعر الدخول لأمر STOP_MARKET في الجهة الخاطئة من السعر الحالي، وسيُفعَّل فوراً. استخدم MARKET."

    class Svc:
        market_data_service = fixture_venue_catalog()
        async def preview_recommendation_async(self, **k):
            raise RecommendationValidationError(H2_TEXT)

    monkeypatch.setattr(webapp, "resolve_webapp_actor", lambda p, r: 1)
    monkeypatch.setattr(webapp, "session_scope", lambda: __import__("contextlib").nullcontext(object()))
    req = types.SimpleNamespace(app=types.SimpleNamespace(state=types.SimpleNamespace(services={"creation_service": Svc()})))
    res = await _endpoint("/recommendations/preview")(_payload(), req)
    assert res["error"]["code"] == "VALIDATION_ERROR"
    assert res["error"]["message"] == H2_TEXT
