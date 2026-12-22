"""Stage 8: no local regex reader exists; every text read is AI-only (offline, fakes only)."""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from services import llm_parser, parsing_manager, provider_router  # noqa: E402
from services.provider_router import ProviderRouter  # noqa: E402

URL = "https://integrate.api.nvidia.com/v1/chat/completions"
GOOD = {"choices": [{"message": {"content": json.dumps({
    "asset": "ETHUSDT", "side": "LONG", "entry": 2450, "stop_loss": 2380, "targets": [2520, 2600]})}}]}
REGEX_OK = {"asset": "BTCUSDT", "side": "LONG", "entry": 1, "stop_loss": 0.5, "targets": [{"price": 2, "close_percent": 100}]}
TEXT = "ETHUSDT long entry 2450 stop 2380 tp 2520 2600"


def _setup(monkeypatch):
    monkeypatch.setenv("NV_K", "k-test")
    monkeypatch.setenv("AI_MODEL_ROUTES", json.dumps([{"name": "r1", "provider": "nvidia", "model": "m1", "api_url": URL,
        "api_key_env": "NV_K", "protocol": "openai", "capabilities": ["text"], "priority": 1}]))
    router = ProviderRouter.from_env()
    calls = {"regex": 0, "llm": 0}

    async def post(url, headers, payload):
        calls["llm"] += 1
        return True, GOOD, 200, "", None, None

    def regex(text, user_id):
        calls["regex"] += 1
        return dict(REGEX_OK)

    monkeypatch.setattr(llm_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(llm_parser, "_post_with_retries", post)
    monkeypatch.setattr(llm_parser, "router_enabled", lambda: True)
    return calls


def test_default_is_ai_only_and_regex_module_is_deleted(monkeypatch):
    calls = _setup(monkeypatch)
    out = asyncio.run(parsing_manager.ParsingManager(user_id=1, text=TEXT).analyze())
    assert out["parser_path_used"] == "llm" and calls == {"regex": 0, "llm": 1}
    assert out["model_info"] == {"provider": "nvidia", "model": "m1", "route": "r1"}
    import importlib.util
    assert importlib.util.find_spec("services.regex_parser") is None


def test_ai_only_skips_regex_and_reports_model(monkeypatch):
    calls = _setup(monkeypatch)
    out = asyncio.run(parsing_manager.ParsingManager(user_id=1, text=TEXT, ai_only=True).analyze())
    assert calls == {"regex": 0, "llm": 1}
    assert out["parser_path_used"] == "llm"
    assert out["model_info"] == {"provider": "nvidia", "model": "m1", "route": "r1"}
    assert out["data"]["asset"] == "ETHUSDT" and "__model_info__" not in out["data"]
