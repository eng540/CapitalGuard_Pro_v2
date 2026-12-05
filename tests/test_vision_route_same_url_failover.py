"""Two routes that share one api_url (every NVIDIA route does) must keep separate identities
in vision failover: the failing route gets the circuit failure, the succeeding one gets the success."""
import asyncio
import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from services import image_parser  # noqa: E402
from services.provider_router import ProviderRouter  # noqa: E402

URL = "https://integrate.api.nvidia.com/v1/chat/completions"
GOOD = {"choices": [{"message": {"content": json.dumps({
    "asset": "ETHUSDT", "side": "LONG", "entry": 2450, "stop_loss": 2380, "targets": [2520, 2600, 2700]})}}]}


class _Resp:
    content = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
    headers = {"content-type": "image/png"}

    def raise_for_status(self):
        pass


class _Client:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, *a, **k):
        return _Resp()


def _run(monkeypatch, first_status, first_body=None, first_ok=False, pre=None):
    monkeypatch.setenv("NV_K", "k-test")
    monkeypatch.setenv("AI_MODEL_ROUTES", json.dumps([
        {"name": n, "provider": "nvidia", "model": m, "api_url": URL, "api_key_env": "NV_K",
         "protocol": "openai", "capabilities": ["vision"], "priority": p}
        for n, m, p in (("primary", "m-primary", 10), ("secondary", "m-secondary", 20))]))
    router = ProviderRouter.from_env()
    assert len(router.routes) == 2
    if pre:
        pre(router)
    calls = []

    async def fake_post(url, headers, payload):
        calls.append(payload["model"])
        if payload["model"] == "m-primary":
            return first_ok, first_body, first_status, "", None, None
        return True, GOOD, 200, "", None, None

    monkeypatch.setattr(image_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(image_parser, "router_enabled", lambda: True)
    monkeypatch.setattr(image_parser, "_post_with_retries", fake_post)
    monkeypatch.setattr(image_parser, "LLM_API_KEY", "x")
    monkeypatch.setattr(image_parser, "LLM_API_URL", URL)
    monkeypatch.setattr(image_parser, "LLM_MODEL", "x")
    monkeypatch.setattr(image_parser.httpx, "AsyncClient", lambda *a, **k: _Client())
    result = asyncio.run(image_parser.parse_with_vision("https://example.invalid/synthetic.png"))
    status = {s["model"]: s["circuit_open"] for s in router.public_status()}
    _run.router = router
    return result, calls, status


def test_same_url_failover_attributes_failure_to_the_failing_route(monkeypatch):
    result, calls, status = _run(monkeypatch, first_status=401)
    assert result is not None and result["asset"] == "ETHUSDT"
    assert calls == ["m-primary", "m-secondary"]
    assert status == {"m-primary": True, "m-secondary": False}


import pytest  # noqa: E402


@pytest.mark.parametrize("status", [429, 500, 503])
def test_quota_or_outage_on_primary_falls_over_without_opening_secondary(monkeypatch, status):
    result, calls, circuit = _run(monkeypatch, first_status=status)
    assert result is not None and result["asset"] == "ETHUSDT"
    assert calls == ["m-primary", "m-secondary"]
    assert circuit["m-secondary"] is False  # success credited to the secondary, never a failure


@pytest.mark.parametrize("body", [{"choices": []}, {"choices": [{"message": {"content": "not json"}}]}, {}])
def test_unusable_200_from_primary_falls_over_to_secondary(monkeypatch, body):
    result, calls, circuit = _run(monkeypatch, first_status=200, first_body=body, first_ok=True)
    assert result is not None and result["asset"] == "ETHUSDT"
    assert calls == ["m-primary", "m-secondary"]


def test_all_routes_failing_returns_none_and_opens_both_circuits_on_permanent_errors(monkeypatch):
    # primary 401 (permanent) and the secondary also fails: nothing is parsed, no exception escapes.
    monkeypatch.setenv("NV_K", "k-test")
    monkeypatch.setenv("AI_MODEL_ROUTES", json.dumps([
        {"name": n, "provider": "nvidia", "model": m, "api_url": URL, "api_key_env": "NV_K",
         "protocol": "openai", "capabilities": ["vision"], "priority": p}
        for n, m, p in (("primary", "m-primary", 10), ("secondary", "m-secondary", 20))]))
    router = ProviderRouter.from_env()

    async def always_401(url, headers, payload):
        return False, None, 401, "", None, None

    monkeypatch.setattr(image_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(image_parser, "router_enabled", lambda: True)
    monkeypatch.setattr(image_parser, "_post_with_retries", always_401)
    monkeypatch.setattr(image_parser, "LLM_API_KEY", "x")
    monkeypatch.setattr(image_parser, "LLM_API_URL", URL)
    monkeypatch.setattr(image_parser, "LLM_MODEL", "x")
    monkeypatch.setattr(image_parser.httpx, "AsyncClient", lambda *a, **k: _Client())
    out = asyncio.run(image_parser.parse_with_vision("https://example.invalid/synthetic.png"))
    assert not (isinstance(out, dict) and out.get("asset"))
    assert {s["model"]: s["circuit_open"] for s in router.public_status()} == {"m-primary": True, "m-secondary": True}


@pytest.mark.parametrize("status", [429, 500, 503])
def test_vision_transient_failure_counts_once_and_does_not_open_primary(monkeypatch, status):
    _run(monkeypatch, first_status=status)
    router = _run.router
    primary = router._circuits["primary"]
    assert primary.failures == 1 and primary.opened_until == 0.0
    assert "secondary" not in router._circuits  # success credited to the secondary


def test_vision_unusable_200_counts_as_one_transient_failure(monkeypatch):
    _run(monkeypatch, first_status=200, first_body={"choices": []}, first_ok=True)
    primary = _run.router._circuits["primary"]
    assert primary.failures == 1 and primary.opened_until == 0.0


def test_vision_permanent_status_opens_primary_at_once(monkeypatch):
    _run(monkeypatch, first_status=403)
    assert _run.router._circuits["primary"].opened_until > 0.0


@pytest.mark.parametrize("content", ["no trading signal here", "[]", json.dumps({"error": "no signal"}), "{not json"])
def test_vision_content_level_non_signal_never_counts_as_provider_failure(monkeypatch, content):
    body = {"choices": [{"message": {"content": content}}]}
    for _ in range(4):  # more than the circuit threshold
        _run(monkeypatch, first_status=200, first_body=body, first_ok=True)
        assert "primary" not in _run.router._circuits


@pytest.mark.parametrize("body", [{"choices": []}, {"choices": [{"message": {"content": ""}}]}, {"x": 1}])
def test_vision_protocol_failure_empty_envelope_counts_once(monkeypatch, body):
    _run(monkeypatch, first_status=200, first_body=body, first_ok=True)
    assert _run.router._circuits["primary"].failures == 1


def test_vision_success_clears_the_secondary_failure_history(monkeypatch):
    def pre(router):
        router.record_failure(router.routes[1], 503)
        assert router._circuits["secondary"].failures == 1
    _run(monkeypatch, first_status=503, pre=pre)
    assert "secondary" not in _run.router._circuits


def _router_only_env(monkeypatch):
    """Production shape: AI_MODEL_ROUTES only, none of the legacy LLM_* variables."""
    monkeypatch.setattr(image_parser, "LLM_API_KEY", "")
    monkeypatch.setattr(image_parser, "LLM_API_URL", "")
    monkeypatch.setattr(image_parser, "LLM_MODEL", "")




def test_router_only_image_url_never_reaches_the_provider_payload(monkeypatch):
    TOKEN_URL = "https://api.telegram.org/file/bot123456:SECRETTOKEN/photos/file_1.jpg"
    payloads = []
    monkeypatch.setenv("NV_K", "k-test")
    monkeypatch.setenv("AI_MODEL_ROUTES", json.dumps([
        {"name": "primary", "provider": "nvidia", "model": "m-primary", "api_url": URL, "api_key_env": "NV_K",
         "protocol": "openai", "capabilities": ["vision"], "priority": 10}]))
    router = ProviderRouter.from_env()

    async def fake_post(url, headers, payload):
        payloads.append(json.dumps(payload))
        return True, GOOD, 200, "", None, None

    class _C(_Client):
        async def get(self, url, *a, **k):
            assert url == TOKEN_URL  # the token URL is used only for the download
            return _Resp()

    monkeypatch.setattr(image_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(image_parser, "router_enabled", lambda: True)
    monkeypatch.setattr(image_parser, "_post_with_retries", fake_post)
    _router_only_env(monkeypatch)
    monkeypatch.setattr(image_parser.httpx, "AsyncClient", lambda *a, **k: _C())
    result = asyncio.run(image_parser.parse_with_vision(TOKEN_URL))
    assert result is not None and result["asset"] == "ETHUSDT"
    assert payloads and all("SECRETTOKEN" not in p and "telegram" not in p and "data:image/" in p for p in payloads)


def test_download_failure_logs_no_token_url(monkeypatch):
    TOKEN_URL = "https://api.telegram.org/file/bot123456:SECRETTOKEN/photos/file_1.jpg"
    logged = []
    monkeypatch.setattr(image_parser.log, "error", lambda *a, **k: logged.append(repr((a, k))))
    monkeypatch.setattr(image_parser.log, "exception", lambda *a, **k: logged.append(repr((a, k))))
    monkeypatch.setattr(image_parser.telemetry_log, "info", lambda *a, **k: logged.append(repr((a, k))))
    monkeypatch.setattr(image_parser, "router_enabled", lambda: True)
    _router_only_env(monkeypatch)
    from services.provider_router import ProviderRoute
    route = ProviderRoute("nvidia", "m", URL, "test-key", "openai", frozenset({"vision"}), 1)
    monkeypatch.setattr(image_parser, "get_provider_router", lambda: ProviderRouter([route]))

    class _Boom(_Client):
        async def get(self, url, *a, **k):
            raise image_parser.httpx.ConnectError(f"cannot reach {url}")

    monkeypatch.setattr(image_parser.httpx, "AsyncClient", lambda *a, **k: _Boom())
    assert asyncio.run(image_parser.parse_with_vision(TOKEN_URL)) is None
    assert logged and not any("SECRETTOKEN" in x for x in logged)


def _chat(obj):
    return {"choices": [{"message": {"content": obj if isinstance(obj, str) else json.dumps(obj)}}]}


@pytest.mark.parametrize("bad", [
    {"asset": "ETHUSDT", "side": "UP", "entry": 1, "stop_loss": 1, "targets": [2]},
    {"asset": "ETHUSDT", "side": "LONG", "entry": "soon", "stop_loss": 1, "targets": [2]},
    {"asset": "ETHUSDT", "side": "LONG", "entry": 1, "stop_loss": 1, "targets": "2,3"},
    {"asset": "ETHUSDT", "side": "LONG", "entry": 1, "stop_loss": 1, "targets": [2, None]},
])
def test_schema_breaking_object_from_primary_switches_route_and_never_feeds_the_circuit(monkeypatch, bad):
    result, calls, circuit = _run(monkeypatch, first_status=200, first_body=_chat(bad), first_ok=True)
    assert calls == ["m-primary", "m-secondary"]          # next route answered
    assert result is not None and result["asset"] == "ETHUSDT"
    assert circuit["m-primary"] is False                   # a bad answer is not a 5xx: circuit stays closed


def test_buy_alias_is_normalised_to_long(monkeypatch):
    ok = {"asset": "ETHUSDT", "side": "buy", "entry": 100, "stop_loss": 90, "targets": [110]}
    result, calls, circuit = _run(monkeypatch, first_status=200, first_body=_chat(ok), first_ok=True)
    assert calls == ["m-primary"] and result["side"] == "LONG"
