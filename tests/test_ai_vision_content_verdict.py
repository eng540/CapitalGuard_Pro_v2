"""Vision path: a model verdict on the image is content, not provider failure (offline, fakes only).

Mirrors the text-path rule (F-29). Mixed results (one route answered, another failed) stay unavailable.
"""
import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from services import image_parser, parsing_manager  # noqa: E402
from services.provider_router import ProviderRoute, ProviderRouter  # noqa: E402
import tests.test_vision_route_same_url_failover as v  # noqa: E402

URL = "https://integrate.api.nvidia.com/v1/chat/completions"


def _body(obj):
    return {"choices": [{"message": {"content": json.dumps(obj)}}]}


def _setup(monkeypatch, replies):
    routes = tuple(ProviderRoute("nvidia", f"m{i}", URL, "k-test", "openai", frozenset({"vision"}), 10 * (i + 1), f"r{i}")
                   for i in range(len(replies)))
    router = ProviderRouter(routes)
    calls = []

    async def post(url, headers, payload):
        i = int(payload["model"][1:])
        calls.append(i)
        return replies[i]

    monkeypatch.setattr(image_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(image_parser, "router_enabled", lambda: True)
    monkeypatch.setattr(image_parser, "_post_with_retries", post)
    monkeypatch.setattr(image_parser.httpx, "AsyncClient", lambda *a, **k: v._Client())
    return calls


def _run():
    return asyncio.run(image_parser.parse_with_vision("https://example.invalid/synthetic.png"))


MISSING = (True, _body({"error": "Missing required fields."}), 200, "")
INVALID = (True, _body({"error": "Financial validation failed (e.g., SL vs Entry)."}), 200, "")
DOWN = (False, None, 503, "")
EMPTY = (True, {"choices": [{"message": {"content": ""}}]}, 200, "")
GOOD = (True, _body({"asset": "ETHUSDT", "side": "LONG", "entry": "100", "stop_loss": "90",
                     "targets": [{"price": "110", "close_percent": 100}]}), 200, "")


def test_all_routes_answer_missing_fields_is_no_signal(monkeypatch):
    calls = _setup(monkeypatch, [MISSING, MISSING])
    assert _run() == {"__error_code__": "no_signal"}
    assert calls == [0, 1]


def test_a_model_declared_invalid_numbers_is_invalid_signal_not_no_signal(monkeypatch):
    _setup(monkeypatch, [INVALID, MISSING])
    assert _run() == {"__error_code__": "invalid_signal"}


def test_mixed_answer_and_provider_failure_stays_unavailable(monkeypatch):
    _setup(monkeypatch, [INVALID, DOWN])
    assert _run() == {"__error_code__": "provider_unavailable"}
    _setup(monkeypatch, [DOWN, MISSING])
    assert _run() == {"__error_code__": "provider_unavailable"}


def test_all_routes_down_stays_unavailable(monkeypatch):
    _setup(monkeypatch, [DOWN, DOWN])
    assert _run() == {"__error_code__": "provider_unavailable"}


def test_empty_body_is_a_provider_side_failure(monkeypatch):
    _setup(monkeypatch, [MISSING, EMPTY])
    assert _run() == {"__error_code__": "provider_unavailable"}


def test_rate_limit_still_wins(monkeypatch):
    _setup(monkeypatch, [MISSING, (False, None, 429, "")])
    assert _run() == {"__error_code__": "provider_rate_limited"}


def test_valid_signal_still_succeeds_after_a_no_signal_route(monkeypatch):
    _setup(monkeypatch, [MISSING, GOOD])
    result = _run()
    assert result["asset"] == "ETHUSDT" and str(result["entry"]) == "100"


def test_manager_surfaces_the_honest_message_and_code(monkeypatch):
    _setup(monkeypatch, [MISSING, MISSING])
    out = asyncio.run(parsing_manager.ParsingManager(1, image_url="https://example.invalid/s.png").analyze_image())
    assert out["status"] == "error" and out["error_code"] == "no_signal"
    assert "unavailable" not in out["error"]
