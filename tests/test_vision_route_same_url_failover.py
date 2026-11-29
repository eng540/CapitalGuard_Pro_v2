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


def _run(monkeypatch, first_status, first_body=None, first_ok=False):
    monkeypatch.setenv("NV_K", "k-test")
    monkeypatch.setenv("AI_MODEL_ROUTES", json.dumps([
        {"name": n, "provider": "nvidia", "model": m, "api_url": URL, "api_key_env": "NV_K",
         "protocol": "openai", "capabilities": ["vision"], "priority": p}
        for n, m, p in (("primary", "m-primary", 10), ("secondary", "m-secondary", 20))]))
    router = ProviderRouter.from_env()
    assert len(router.routes) == 2
    calls = []

    async def fake_post(url, headers, payload):
        calls.append(payload["model"])
        if payload["model"] == "m-primary":
            return first_ok, first_body, first_status, ""
        return True, GOOD, 200, ""

    monkeypatch.setattr(image_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(image_parser, "router_enabled", lambda: True)
    monkeypatch.setattr(image_parser, "_post_with_retries", fake_post)
    monkeypatch.setattr(image_parser, "LLM_API_KEY", "x")
    monkeypatch.setattr(image_parser, "LLM_API_URL", URL)
    monkeypatch.setattr(image_parser, "LLM_MODEL", "x")
    monkeypatch.setattr(image_parser.httpx, "AsyncClient", lambda *a, **k: _Client())
    result = asyncio.run(image_parser.parse_with_vision("https://example.invalid/synthetic.png"))
    status = {s["model"]: s["circuit_open"] for s in router.public_status()}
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
        return False, None, 401, ""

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
