"""Gemini fallback route: strict allow-list, whitelisted extra body, per-route timeout, real failover order."""
import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from services import image_parser, parsing_utils  # noqa: E402
from services.provider_router import ProviderRouter  # noqa: E402
from tests.test_vision_route_same_url_failover import GOOD, URL, _Client  # noqa: E402

G_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"


def _routes(monkeypatch, entries):
    monkeypatch.setenv("NV_K", "nv")
    monkeypatch.setenv("GEMINI_API_KEY", "gm")
    monkeypatch.setenv("AI_MODEL_ROUTES", json.dumps(entries))
    return ProviderRouter.from_env()


def _g(**over):
    e = {"name": "gemini", "provider": "google", "model": "gemini-3.5-flash", "api_url": G_URL, "api_key_env": "GEMINI_API_KEY",
         "protocol": "openai", "capabilities": ["text", "vision"], "priority": 30,
         "extra_body": {"reasoning_effort": "low"}, "timeout": 20}
    e.update(over)
    return e


def test_google_route_loads_with_extra_body_and_timeout(monkeypatch):
    (route,) = _routes(monkeypatch, [_g()]).routes
    assert route.provider == "google" and route.extra_body == (("reasoning_effort", "low"),) and route.timeout == 20.0
    assert route.headers()["Authorization"] == "Bearer gm"


@pytest.mark.parametrize("bad", [
    {"api_url": "http://generativelanguage.googleapis.com/v1beta/openai/chat/completions"},
    {"api_url": "https://generativelanguage.googleapis.com.evil.example/v1beta/openai/chat/completions"},
    {"api_url": "https://user:pw@generativelanguage.googleapis.com/v1beta/openai/chat/completions"},
    {"api_url": "https://generativelanguage.googleapis.com/v1beta/models/x:generateContent"},
    {"api_url": "https://evil.googleapis.com/v1beta/openai/chat/completions"},
    {"api_url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions?key=AIzaFAKEFAKEFAKEFAKEFAKEFAKE12345"},
    {"api_url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions#frag"},
    {"api_url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions;p=1"},
    {"protocol": "fal"},
    {"protocol": "anthropic"},
    {"api_url": "https://generativelanguage.googleapis.com:8443/v1beta/openai/chat/completions"},
])
def test_google_route_url_is_strict(monkeypatch, bad):
    assert _routes(monkeypatch, [_g(**bad)]).routes == ()


def test_extra_body_is_whitelisted_and_timeout_clamped(monkeypatch):
    (route,) = _routes(monkeypatch, [_g(extra_body={"reasoning_effort": "low", "model": "evil", "messages": [], "stream": True}, timeout=999)]).routes
    assert route.extra_body == (("reasoning_effort", "low"),) and route.timeout == 30.0
    (route,) = _routes(monkeypatch, [_g(extra_body={"reasoning_effort": "ultra"}, timeout="x")]).routes
    assert route.extra_body == () and route.timeout is None
    (route,) = _routes(monkeypatch, [_g(timeout=0.1)]).routes
    assert route.timeout == 2.0


def test_vision_failover_nvidia_then_gemini_with_gemini_body_and_timeout(monkeypatch):
    router = _routes(monkeypatch, [
        {"name": n, "provider": "nvidia", "model": m, "api_url": URL, "api_key_env": "NV_K", "protocol": "openai", "capabilities": ["vision"], "priority": p}
        for n, m, p in (("a", "m-a", 10), ("b", "m-b", 20))] + [_g()])
    seen = []

    async def fake_post(url, headers, payload):
        seen.append((payload["model"], payload.get("reasoning_effort"), parsing_utils._ROUTE_TIMEOUT.get(), headers["Authorization"]))
        if payload["model"].startswith("m-"):
            return False, None, 503, ""
        return True, GOOD, 200, ""

    monkeypatch.setattr(image_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(image_parser, "router_enabled", lambda: True)
    monkeypatch.setattr(image_parser, "_post_with_retries", fake_post)
    monkeypatch.setattr(image_parser, "LLM_API_KEY", "x")
    monkeypatch.setattr(image_parser, "LLM_API_URL", URL)
    monkeypatch.setattr(image_parser, "LLM_MODEL", "x")
    monkeypatch.setattr(image_parser.httpx, "AsyncClient", lambda *a, **k: _Client())
    result = asyncio.run(image_parser.parse_with_vision("https://example.invalid/synthetic.png"))
    assert result is not None and result["asset"] == "ETHUSDT"
    assert seen == [("m-a", None, None, "Bearer nv"), ("m-b", None, None, "Bearer nv"), ("gemini-3.5-flash", "low", 20.0, "Bearer gm")]


def test_per_route_timeout_reaches_the_http_call_and_resets(monkeypatch):
    from services.provider_gate import PostGate
    from datetime import datetime, timedelta, timezone
    gate = PostGate(gap=0)
    gate.approve_budget(10, datetime.now(timezone.utc)+timedelta(hours=1))
    monkeypatch.setattr(parsing_utils, "POST_GATE", gate)
    used = []

    class C:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None, timeout=None):
            used.append(timeout)

            class R:
                status_code = 200
                text = "{}"

                def json(self):
                    return {}

            return R()

    monkeypatch.setattr(parsing_utils.httpx, "AsyncClient", lambda *a, **k: C())

    async def go():
        with parsing_utils.routed_call(20.0):
            await parsing_utils._post_with_retries("https://x.invalid", {}, {})
        with parsing_utils.routed_call():
            await parsing_utils._post_with_retries("https://x.invalid", {}, {})

    monkeypatch.delenv("AI_ROUTE_TIMEOUT_SECONDS", raising=False)
    asyncio.run(go())
    assert used == [20.0, 8.0]


def test_route_timeout_context_is_restored_on_exit():
    assert parsing_utils._ROUTE_TIMEOUT.get() is None
    with parsing_utils.routed_call(20.0):
        assert parsing_utils._ROUTE_TIMEOUT.get() == 20.0
    assert parsing_utils._ROUTE_TIMEOUT.get() is None and parsing_utils._ROUTED_CALL.get() is False


def test_text_route_gets_gemini_body_and_timeout(monkeypatch):
    from services import llm_parser

    router = _routes(monkeypatch, [_g(capabilities=["text"])])
    seen = []

    async def post(url, headers, payload):
        seen.append((payload.get("reasoning_effort"), parsing_utils._ROUTE_TIMEOUT.get()))
        return True, GOOD, 200, ""

    monkeypatch.setattr(llm_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(llm_parser, "_post_with_retries", post)
    out = asyncio.run(llm_parser._parse_with_configured_routes("ETH long"))
    assert out["asset"] == "ETHUSDT" and seen == [("low", 20.0)]


def test_redactor_masks_google_api_keys():
    out = parsing_utils.redact_sensitive_text("GET https://x/?key=AIzaSyFAKEFAKEFAKEFAKEFAKEFAKE123456 failed")
    assert "AIza" not in out and "<redacted>" in out
