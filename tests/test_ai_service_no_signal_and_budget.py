"""F-29 (non-signal text is not provider failure) and the per-route time budget (offline, fakes only)."""
import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from services import llm_parser, parsing_manager, parsing_utils  # noqa: E402
from services.provider_router import ProviderRouter  # noqa: E402

URL = "https://integrate.api.nvidia.com/v1/chat/completions"
NO_SIGNAL = {"choices": [{"message": {"content": json.dumps({"error": "Missing data"})}}]}


def _router(monkeypatch, n=2):
    monkeypatch.setenv("NV_K", "k-test")
    monkeypatch.setenv("AI_MODEL_ROUTES", json.dumps([
        {"name": f"r{i}", "provider": "nvidia", "model": f"m{i}", "api_url": URL, "api_key_env": "NV_K",
         "protocol": "openai", "capabilities": ["text"], "priority": 10 * (i + 1)} for i in range(n)]))
    return ProviderRouter.from_env()


def _install(monkeypatch, router, body):
    calls = []

    async def post(url, headers, payload):
        calls.append(payload["model"])
        return True, body, 200, ""

    monkeypatch.setattr(llm_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(llm_parser, "_post_with_retries", post)
    return calls


def test_non_signal_text_is_a_content_result_not_a_provider_failure(monkeypatch):
    router = _router(monkeypatch)
    calls = _install(monkeypatch, router, NO_SIGNAL)
    for _ in range(5):  # far more than the circuit threshold of 3
        out = asyncio.run(llm_parser._parse_with_configured_routes("good morning everyone"))
        assert out == {"__error_code__": "no_signal"}
    assert calls == ["m0"] * 5          # no failover for a content verdict
    assert router._circuits == {}        # route stays healthy, no failure counted
    assert [r.model for r in router.routes_for("text")] == ["m0", "m1"]


@pytest.mark.parametrize("content", [
    json.dumps({"error": "Missing data"}), "no trading signal here", "[]",
    json.dumps({"asset": None, "side": None, "entry": None, "stop_loss": None, "targets": []}),
])
def test_every_non_signal_form_is_content_not_failure(monkeypatch, content):
    router = _router(monkeypatch)
    calls = _install(monkeypatch, router, {"choices": [{"message": {"content": content}}]})
    for _ in range(4):
        assert asyncio.run(llm_parser._parse_with_configured_routes("hello")) == {"__error_code__": "no_signal"}
    assert calls == ["m0"] * 4 and router._circuits == {}


@pytest.mark.parametrize("content", [
    json.dumps({"asset": "BTCUSDT", "side": "UP", "entry": 1, "stop_loss": 1, "targets": []}),            # side not in the schema
    json.dumps({"asset": "BTCUSDT", "side": "LONG", "entry": "soon", "stop_loss": 1, "targets": []}),     # entry not a number
    json.dumps({"asset": "BTCUSDT", "side": "LONG", "entry": 1, "stop_loss": 1, "targets": "95,94"}),     # targets not a list
    json.dumps({"asset": "BTCUSDT", "side": "LONG", "entry": 1, "stop_loss": 1, "targets": [{"price": "x"}]}),
    json.dumps({"asset": "BTCUSDT", "side": "LONG", "entry": 1, "stop_loss": 1, "targets": [95, None]}),
    '{"asset": "BTCUSDT", "side": "LONG", "entry": NaN, "stop_loss": 1, "targets": []}',
    '{"asset": "BTCUSDT", "side": "LONG", "entry": 1, "stop_loss": Infinity, "targets": []}',
])
def test_schema_breaking_output_is_never_parsed_it_switches_route_without_feeding_the_circuit(monkeypatch, content):
    router = _router(monkeypatch)
    calls = _install(monkeypatch, router, {"choices": [{"message": {"content": content}}]})
    out = asyncio.run(llm_parser._parse_with_configured_routes("hello"))
    assert calls[:2] == ["m0", "m1"]                           # the next route was tried
    assert out == {"__error_code__": "malformed_output"}       # every route answered but malformed: one retry class, not an outage
    assert router._circuits == {}                              # a bad answer is not a 5xx: the circuit is untouched


def test_partial_and_targets_only_objects_are_valid_and_not_rejected():
    from services import llm_parser as lp
    assert lp._schema_ok({"asset": "BTCUSDT", "side": "LONG", "entry": 60000})
    assert lp._schema_ok({"targets": [{"price": 95000}, 94000]})
    assert lp._classify_llm_output(json.dumps({"targets": [95000, 94000]}))[0] in {"ok", "content"}  # never "malformed"
    assert lp._classify_llm_output(json.dumps({"asset": None, "side": None, "entry": None, "stop_loss": None, "targets": []}))[0] == "content"


def test_a_valid_object_after_a_malformed_route_is_used(monkeypatch):
    router = _router(monkeypatch)
    good = {"asset": "BTCUSDT", "side": "LONG", "entry": 60000, "stop_loss": 59500, "targets": [60500, 61000]}
    answers = iter([json.dumps({"asset": "BTCUSDT", "side": "UP", "entry": 1}), json.dumps(good)])
    async def post(url, headers, payload):
        return True, {"choices": [{"message": {"content": next(answers)}}]}, 200, ""
    monkeypatch.setattr(llm_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(llm_parser, "_post_with_retries", post)
    out = asyncio.run(llm_parser._parse_with_configured_routes("BTCUSDT LONG entry 60000"))
    assert out["asset"] == "BTCUSDT" and out["side"] == "LONG"


def test_parsing_manager_reports_no_signal_with_honest_message(monkeypatch):
    router = _router(monkeypatch)
    _install(monkeypatch, router, NO_SIGNAL)
    monkeypatch.setattr(llm_parser, "router_enabled", lambda: True)
    monkeypatch.setattr(parsing_manager.regex_parser, "parse_with_regex", lambda *a, **k: None)
    result = asyncio.run(parsing_manager.ParsingManager("good morning", 1).analyze())
    assert result["status"] == "error"
    assert result["error_code"] == "no_signal"
    assert result["error"] == "Could not recognize a valid trade signal."
    assert "unavailable" not in result["error"] and "rate-limited" not in result["error"]


def test_real_outage_still_reports_unavailable(monkeypatch):
    router = _router(monkeypatch)
    async def post(url, headers, payload):
        return False, None, 503, ""
    monkeypatch.setattr(llm_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(llm_parser, "_post_with_retries", post)
    assert asyncio.run(llm_parser._parse_with_configured_routes("ETH long")) == {"__error_code__": "provider_unavailable"}


class _Cap:
    timeouts = []
    n = 0

    def __init__(self, *a, **k): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False

    async def post(self, url, headers=None, json=None, timeout=None):
        _Cap.timeouts.append(timeout)
        _Cap.n += 1
        raise httpx.ConnectTimeout("x")


def _real_post(monkeypatch, routed):
    from services.provider_gate import PostGate
    from datetime import datetime, timedelta, timezone
    gate = PostGate(gap=0)
    gate.approve_budget(10, datetime.now(timezone.utc)+timedelta(hours=1))
    monkeypatch.setattr(parsing_utils, "POST_GATE", gate)
    _Cap.timeouts, _Cap.n = [], 0
    monkeypatch.setattr(parsing_utils.httpx, "AsyncClient", _Cap)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(parsing_utils.asyncio, "sleep", lambda s: real_sleep(0))
    async def go():
        if routed:
            with parsing_utils.routed_call():
                return await parsing_utils._post_with_retries(URL, {}, {})
        return await parsing_utils._post_with_retries(URL, {}, {})
    return asyncio.run(go())


def test_routed_calls_use_short_single_attempt_unrouted_keep_legacy_limits(monkeypatch):
    monkeypatch.delenv("AI_ROUTE_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("AI_ROUTE_MAX_ATTEMPTS", raising=False)
    _real_post(monkeypatch, routed=True)
    assert _Cap.timeouts == [8.0]
    _real_post(monkeypatch, routed=False)
    assert _Cap.timeouts == [30.0, 30.0]  # legacy: 30s, 2 attempts


def test_worst_case_two_route_budget_fits_the_bot_20s_timeout(monkeypatch):
    monkeypatch.delenv("AI_ROUTE_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("AI_ROUTE_MAX_ATTEMPTS", raising=False)
    timeout, attempts = parsing_utils.routed_call_limits()
    assert 2 * timeout * attempts < 20.0


@pytest.mark.parametrize("val,expected", [("1", 2.0), ("999", 30.0), ("abc", 8.0), ("5", 5.0)])
def test_route_timeout_env_is_clamped(monkeypatch, val, expected):
    monkeypatch.setenv("AI_ROUTE_TIMEOUT_SECONDS", val)
    assert parsing_utils.routed_call_limits()[0] == expected


def test_routed_flag_does_not_leak_after_the_call(monkeypatch):
    _real_post(monkeypatch, routed=True)
    assert parsing_utils._ROUTED_CALL.get() is False


def test_text_route_calls_run_inside_the_routed_limits(monkeypatch):
    router = _router(monkeypatch)
    seen = []
    async def post(url, headers, payload):
        seen.append(parsing_utils._ROUTED_CALL.get())
        return False, None, 503, ""
    monkeypatch.setattr(llm_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(llm_parser, "_post_with_retries", post)
    asyncio.run(llm_parser._parse_with_configured_routes("ETH long"))
    assert seen == [True, True]


def test_vision_route_calls_run_inside_the_routed_limits(monkeypatch):
    from services import image_parser
    import tests.test_vision_route_same_url_failover as v
    router = _router(monkeypatch)
    router = ProviderRouter(tuple(
        type(r)(r.provider, r.model, r.api_url, r.api_key, r.protocol, frozenset({"vision"}), r.priority, r.name)
        for r in router.routes))
    seen = []

    async def post(url, headers, payload):
        seen.append(parsing_utils._ROUTED_CALL.get())
        return False, None, 503, ""

    monkeypatch.setattr(image_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(image_parser, "router_enabled", lambda: True)
    monkeypatch.setattr(image_parser, "_post_with_retries", post)
    monkeypatch.setattr(image_parser, "LLM_API_KEY", "x")
    monkeypatch.setattr(image_parser, "LLM_API_URL", URL)
    monkeypatch.setattr(image_parser, "LLM_MODEL", "x")
    monkeypatch.setattr(image_parser.httpx, "AsyncClient", lambda *a, **k: v._Client())
    asyncio.run(image_parser.parse_with_vision("https://example.invalid/synthetic.png"))
    assert seen == [True, True]


def test_side_aliases_are_normalised_before_validation(monkeypatch):
    router = _router(monkeypatch)
    body = {"asset": "BTCUSDT", "side": "شراء", "entry": 100, "stop_loss": 90, "targets": [110]}
    _install(monkeypatch, router, {"choices": [{"message": {"content": json.dumps(body)}}]})
    out = asyncio.run(llm_parser._parse_with_configured_routes("x"))
    assert out["side"] == "LONG"


def test_stray_brace_prose_is_content_not_malformed():
    from services import llm_parser as lp
    assert lp._classify_llm_output("there is no signal } here")[0] == "content"
    assert lp._classify_llm_output("no signal { sorry")[0] == "content"
    assert lp._classify_llm_output("{not json")[0] == "content"
