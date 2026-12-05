import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from services.provider_router import ProviderRouter, extract_text_response


def test_router_loads_routes_from_json_using_secret_env_names(monkeypatch):
    monkeypatch.setenv("ROUTER_OPENROUTER_KEY", "router-key")
    monkeypatch.setenv(
        "AI_MODEL_ROUTES",
        json.dumps([
            {
                "name": "primary",
                "provider": "openrouter",
                "model": "stealth/ox-alpha",
                "api_url": "https://openrouter.ai/api/v1/chat/completions",
                "api_key_env": "ROUTER_OPENROUTER_KEY",
                "protocol": "openai",
                "capabilities": ["text", "vision"],
                "priority": 10,
            },
            {
                "name": "vision-fallback",
                "provider": "huggingface",
                "model": "zai-org/GLM-4.5V",
                "api_url": "https://router.huggingface.co/v1/chat/completions",
                "api_key_env": "HUGGINGFACE_TOKEN",
                "protocol": "openai",
                "capabilities": ["vision"],
                "priority": 20,
            },
        ]),
    )
    monkeypatch.setenv("HUGGINGFACE_TOKEN", "hf-key")

    router = ProviderRouter.from_env()
    routes = router.routes_for("vision")

    assert [route.route_name for route in routes] == ["primary", "vision-fallback"]
    assert routes[0].headers()["Authorization"] == "Bearer router-key"
    assert routes[1].headers()["Authorization"] == "Bearer hf-key"


def test_router_circuit_breaker_temporarily_removes_unhealthy_route(monkeypatch):
    monkeypatch.setenv("ROUTER_KEY", "key")
    monkeypatch.setenv("AI_MODEL_ROUTES", json.dumps([{
        "name": "route",
        "provider": "openrouter",
        "model": "model-a",
        "api_url": "https://openrouter.ai/api/v1/chat/completions",
        "api_key_env": "ROUTER_KEY",
        "capabilities": ["text"],
        "priority": 1,
    }]))
    router = ProviderRouter.from_env()
    route = router.routes_for("text")[0]

    for _ in range(3):
        router.record_failure(route, 503)

    assert router.routes_for("text") == []
    assert router.public_status()[0]["circuit_open"] is True


def test_extract_text_response_supports_openai_and_fal_envelopes():
    assert extract_text_response({"choices": [{"message": {"content": '{"asset":"BTCUSDT"}'}}]})
    assert extract_text_response({"output": {"text": "fal output"}}) == "fal output"


import pytest


@pytest.mark.asyncio
async def test_text_router_fails_over_from_openrouter_to_huggingface(monkeypatch):
    monkeypatch.setenv("AI_ROUTER_ENABLED", "1")
    monkeypatch.setenv("ROUTER_KEY", "primary-key")
    monkeypatch.setenv("HF_KEY", "fallback-key")
    monkeypatch.setenv(
        "AI_MODEL_ROUTES",
        json.dumps([
            {
                "name": "openrouter-primary",
                "provider": "openrouter",
                "model": "stealth/ox-alpha",
                "api_url": "https://openrouter.ai/api/v1/chat/completions",
                "api_key_env": "ROUTER_KEY",
                "capabilities": ["text"],
                "priority": 10,
            },
            {
                "name": "hf-fallback",
                "provider": "huggingface",
                "model": "zai-org/GLM-4.5V",
                "api_url": "https://router.huggingface.co/v1/chat/completions",
                "api_key_env": "HF_KEY",
                "capabilities": ["text"],
                "priority": 20,
            },
        ]),
    )

    from services import llm_parser

    attempts = []

    async def fake_post(url, headers, payload):
        attempts.append((url, headers, payload))
        if "openrouter.ai" in url:
            return False, {"error": "rate limited"}, 429, "rate limited", None, None
        return True, {
            "choices": [{"message": {"content": json.dumps({
                "asset": "BTCUSDT",
                "side": "LONG",
                "entry": 100,
                "stop_loss": 95,
                "targets": [{"price": 110, "close_percent": 100}],
            })}}],
        }, 200, "ok", None, None

    monkeypatch.setattr(llm_parser, "_post_with_retries", fake_post)
    result = await llm_parser.parse_with_llm("#BTC LONG entry 100 stop 95 target 110")

    assert result["asset"] == "BTCUSDT"
    assert [attempt[0] for attempt in attempts] == [
        "https://openrouter.ai/api/v1/chat/completions",
        "https://router.huggingface.co/v1/chat/completions",
    ]
    assert attempts[1][2]["model"] == "zai-org/GLM-4.5V"


def test_legacy_provider_order_builds_fal_endpoint_and_huggingface_route(monkeypatch):
    monkeypatch.setenv("AI_LEGACY_ROUTES_ENABLED", "1")
    monkeypatch.delenv("AI_MODEL_ROUTES", raising=False)
    monkeypatch.setenv("AI_PROVIDER_ORDER", "fal,huggingface")
    monkeypatch.setenv("FAL_KEY", "fal-key")
    monkeypatch.setenv("FAL_MODEL", "fal-ai/vision-model")
    monkeypatch.setenv("HUGGINGFACE_TOKEN", "hf-key")
    monkeypatch.setenv("HUGGINGFACE_MODEL", "zai-org/GLM-4.5V")

    routes = ProviderRouter.from_env().routes

    assert routes[0].api_url == "https://fal.run/fal-ai/vision-model"
    assert routes[0].protocol == "fal"
    assert routes[0].headers()["Authorization"] == "Key fal-key"
    assert routes[1].api_url == "https://router.huggingface.co/v1/chat/completions"
    assert routes[1].headers()["Authorization"] == "Bearer hf-key"


def test_json_router_rejects_custom_urls_by_default(monkeypatch):
    monkeypatch.setenv("ROUTER_KEY", "key")
    monkeypatch.setenv("AI_MODEL_ROUTES", json.dumps([{
        "provider": "openrouter",
        "model": "model-a",
        "api_url": "http://internal-service:8000/parse",
        "api_key_env": "ROUTER_KEY",
        "capabilities": ["text"],
    }]))
    assert ProviderRouter.from_env().routes == ()



def test_router_permanently_isolates_credential_and_route_failures(monkeypatch):
    monkeypatch.setenv("ROUTER_KEY", "key")
    monkeypatch.setenv("AI_MODEL_ROUTES", json.dumps([{
        "name": "route",
        "provider": "openrouter",
        "model": "model-a",
        "api_url": "https://openrouter.ai/api/v1/chat/completions",
        "api_key_env": "ROUTER_KEY",
        "capabilities": ["vision"],
        "priority": 1,
    }]))
    monkeypatch.setenv("AI_CIRCUIT_PERMANENT_COOLDOWN_SECONDS", "900")

    router = ProviderRouter.from_env()
    route = router.routes_for("vision")[0]
    router.record_failure(route, 403)

    assert router.routes_for("vision") == []
    assert router.public_status()[0]["circuit_open"] is True


# --- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE ---


def _nvidia_routes(monkeypatch, url, provider="nvidia", allow=None):
    monkeypatch.setenv("NV_TEST_KEY", "k-test")
    monkeypatch.setenv("AI_MODEL_ROUTES", json.dumps([{
        "name": "n", "provider": provider, "model": "m", "api_url": url,
        "api_key_env": "NV_TEST_KEY", "protocol": "openai", "capabilities": ["text"],
    }]))
    if allow is None:
        monkeypatch.delenv("AI_ALLOW_CUSTOM_PROVIDER_URLS", raising=False)
    else:
        monkeypatch.setenv("AI_ALLOW_CUSTOM_PROVIDER_URLS", allow)
    from services.provider_router import _routes_from_json_env
    return _routes_from_json_env()


def test_nvidia_route_allowed_only_for_exact_https_host(monkeypatch):
    ok = _nvidia_routes(monkeypatch, "https://integrate.api.nvidia.com/v1/chat/completions")
    assert [r.provider for r in ok] == ["nvidia"]
    for bad in (
        "http://integrate.api.nvidia.com/v1/chat/completions",
        "https://integrate.api.nvidia.com.evil.example/v1/chat/completions",
        "https://evil.example/integrate.api.nvidia.com/v1",
        "https://api.nvidia.com/v1/chat/completions",
        "https://integrate.api.nvidia.com:8443/v1/chat/completions",
        "https://user@integrate.api.nvidia.com@evil.example/v1",
    ):
        assert _nvidia_routes(monkeypatch, bad) == [], bad


def test_nvidia_allowlist_does_not_open_other_hosts_or_labels(monkeypatch):
    # another provider label pointing at the NVIDIA host, and nvidia pointing elsewhere, stay rejected
    assert _nvidia_routes(monkeypatch, "https://integrate.api.nvidia.com/v1/chat/completions", provider="custom") == []
    assert _nvidia_routes(monkeypatch, "https://example.com/v1/chat/completions", provider="nvidia") == []


def test_nvidia_malformed_port_or_userinfo_is_ignored_and_valid_sibling_survives(monkeypatch):
    monkeypatch.setenv("NV_TEST_KEY", "k-test")
    monkeypatch.setenv("OR_TEST_KEY", "k-or")
    monkeypatch.delenv("AI_ALLOW_CUSTOM_PROVIDER_URLS", raising=False)
    def entry(provider, url, key):
        return {"name": provider, "provider": provider, "model": "m", "api_url": url,
                "api_key_env": key, "protocol": "openai", "capabilities": ["text"]}
    for bad in ("https://integrate.api.nvidia.com:99999/v1/chat/completions",
                "https://integrate.api.nvidia.com:abc/v1/chat/completions",
                "https://u:p@integrate.api.nvidia.com/v1/chat/completions",
                "https://u@integrate.api.nvidia.com/v1/chat/completions"):
        monkeypatch.setenv("AI_MODEL_ROUTES", json.dumps([
            entry("openrouter", "https://openrouter.ai/api/v1/chat/completions", "OR_TEST_KEY"),
            entry("nvidia", bad, "NV_TEST_KEY"),
        ]))
        from services.provider_router import _routes_from_json_env
        assert [r.provider for r in _routes_from_json_env()] == ["openrouter"], bad


def _route(model, key="k"):
    from services.provider_router import ProviderRoute
    return ProviderRoute("gemini", model, "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", key, "openai", frozenset({"text"}), 10, model, (), None)


def test_a_429_rests_that_route_at_once_and_the_next_key_or_model_answers(monkeypatch):
    monkeypatch.setenv("AI_RATE_LIMIT_COOLDOWN_SECONDS", "45")
    a, b = _route("m-a", "key1"), _route("m-b", "key2")
    r = ProviderRouter([a, b])
    assert len(r.routes_for("text")) == 2
    r.record_failure(r.routes[0], 429)
    left = r.routes_for("text")
    assert len(left) == 2 and left[0] is r.routes[1] and left[1] is r.routes[0]  # demoted, not removed
    # control: a 503 needs the failure threshold before it rests the route
    r2 = ProviderRouter([_route("m-b")])
    r2.record_failure(r2.routes[0], 503)
    assert len(r2.routes_for("text")) == 1


def test_min_interval_spaces_out_uses_of_one_route(monkeypatch):
    monkeypatch.setenv("AI_ROUTE_MIN_INTERVAL_SECONDS", "30")
    r = ProviderRouter([_route("m-a"), _route("m-b")])
    assert [x.model for x in r.routes_for("text")][0] == "m-a"
    assert [x.model for x in r.routes_for("text")] == ["m-b"]


def test_min_interval_never_leaves_no_route_it_falls_back_to_the_least_recently_used(monkeypatch):
    monkeypatch.setenv("AI_ROUTE_MIN_INTERVAL_SECONDS", "30")
    r = ProviderRouter([_route("m-a"), _route("m-b")])
    assert r.routes_for("text")[0].model == "m-a"
    assert r.routes_for("text")[0].model == "m-b"
    third = r.routes_for("text")
    assert [x.model for x in third] == ["m-a"]  # both just used: the one used longest ago answers
    assert r.routes_for("text")[0].model == "m-b"  # and its stamp moved, so they alternate
