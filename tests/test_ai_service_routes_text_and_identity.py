"""Text-path failover, route-name uniqueness and the /ready route view (offline, fakes only)."""
import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from services import llm_parser, provider_router  # noqa: E402
from services.provider_router import ProviderRouter  # noqa: E402

URL = "https://integrate.api.nvidia.com/v1/chat/completions"
GOOD = {"choices": [{"message": {"content": json.dumps({
    "asset": "ETHUSDT", "side": "LONG", "entry": 2450, "stop_loss": 2380, "targets": [2520, 2600]})}}]}


def _routes(monkeypatch, entries):
    monkeypatch.setenv("NV_K", "k-test")
    monkeypatch.setenv("AI_MODEL_ROUTES", json.dumps(entries))
    return ProviderRouter.from_env()


def _entry(name, model, prio):
    return {"name": name, "provider": "nvidia", "model": model, "api_url": URL, "api_key_env": "NV_K",
            "protocol": "openai", "capabilities": ["text"], "priority": prio}


def _text(monkeypatch, router, first):
    calls = []

    async def post(url, headers, payload):
        calls.append(payload["model"])
        if payload["model"] == "m1":
            return first
        return True, GOOD, 200, "", None, None

    monkeypatch.setattr(llm_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(llm_parser, "_post_with_retries", post)
    return asyncio.run(llm_parser._parse_with_configured_routes("ETH long")), calls


@pytest.mark.parametrize("first", [(False, None, 429, "", None, None), (False, None, 503, "", None, None), (True, {"choices": []}, 200, "", None, None),
                                   (True, {"choices": [{"message": {"content": ""}}]}, 200, "", None, None)])
def test_text_primary_quota_outage_or_unusable_200_falls_over(monkeypatch, first):
    router = _routes(monkeypatch, [_entry("a", "m1", 10), _entry("b", "m2", 20)])
    out, calls = _text(monkeypatch, router, first)
    assert out["asset"] == "ETHUSDT" and calls == ["m1", "m2"]


def test_text_all_fail_reports_rate_limit_or_unavailable(monkeypatch):
    router = _routes(monkeypatch, [_entry("a", "m1", 10)])
    out, _ = _text(monkeypatch, router, (False, None, 429, "", None, None))
    assert out == {"__error_code__": "provider_rate_limited"}
    router = _routes(monkeypatch, [_entry("a", "m1", 10)])
    out, _ = _text(monkeypatch, router, (False, None, 503, "", None, None))
    assert out == {"__error_code__": "provider_unavailable"}


def test_duplicate_route_name_is_ignored_so_circuits_never_share(monkeypatch):
    router = _routes(monkeypatch, [_entry("same", "m1", 10), _entry("same", "m2", 20)])
    assert [r.model for r in router.routes] == ["m1"]


def test_unnamed_routes_with_same_provider_and_model_collapse_to_one(monkeypatch):
    e1, e2 = _entry("", "m1", 10), _entry("", "m1", 20)
    router = _routes(monkeypatch, [e1, e2])
    assert len(router.routes) == 1


def test_same_url_different_models_keep_distinct_default_names(monkeypatch):
    e1, e2 = _entry("", "m1", 10), _entry("", "m2", 20)
    router = _routes(monkeypatch, [e1, e2])
    assert [r.model for r in router.routes] == ["m1", "m2"]


def _circ(router, name):
    return router._circuits.get(name)


@pytest.mark.parametrize("first", [(False, None, 429, "", None, None), (False, None, 503, "", None, None), (True, {"choices": []}, 200, "", None, None)])
def test_text_transient_or_unusable_200_counts_one_failure_without_opening_primary(monkeypatch, first):
    router = _routes(monkeypatch, [_entry("a", "m1", 10), _entry("b", "m2", 20)])
    _text(monkeypatch, router, first)
    primary = _circ(router, "a")
    assert primary is not None and primary.failures == 1 and primary.opened_until == 0.0
    assert _circ(router, "b") is None  # success credited to the secondary clears/never creates a failure


def test_text_permanent_status_opens_primary_immediately(monkeypatch):
    router = _routes(monkeypatch, [_entry("a", "m1", 10), _entry("b", "m2", 20)])
    _text(monkeypatch, router, (False, None, 401, "", None, None))
    assert _circ(router, "a").opened_until > 0.0 and _circ(router, "b") is None


def test_success_clears_a_previously_failing_route(monkeypatch):
    router = _routes(monkeypatch, [_entry("b", "m2", 20)])
    router.record_failure(router.routes[0], 503)
    assert _circ(router, "b").failures == 1
    _text(monkeypatch, router, (True, GOOD, 200, "", None, None))  # m2 succeeds in _text
    assert _circ(router, "b") is None


def test_three_unusable_200s_open_the_circuit_like_transient_failures(monkeypatch):
    router = _routes(monkeypatch, [_entry("a", "m1", 10), _entry("b", "m2", 20)])
    for _ in range(3):
        _text(monkeypatch, router, (True, {"choices": []}, 200, "", None, None))
    assert _circ(router, "a").opened_until > 0.0
    assert [r.model for r in router.routes_for("text")] == ["m2"]
