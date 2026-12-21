"""A market entry (no number, entry_kind MARKET) survives the ai-service end to end with entry null.
Before: the prompt said error, normalization dropped ENTRY_INVALID, and the response model required an entry string
(measured 0 of 3 market-entry cases parsed). Offline, fakes only."""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from main import _serialize_data_for_response  # noqa: E402
from schemas import ParsedDataResponse  # noqa: E402
from services import llm_parser, parsing_manager, provider_router  # noqa: E402
from services.provider_router import ProviderRouter  # noqa: E402

URL = "https://integrate.api.nvidia.com/v1/chat/completions"


def _reply(obj):
    return {"choices": [{"message": {"content": json.dumps(obj)}}]}


def _setup(monkeypatch, obj):
    monkeypatch.setenv("NV_K", "k-test")
    monkeypatch.setenv("AI_MODEL_ROUTES", json.dumps([{"name": "r1", "provider": "nvidia", "model": "m1", "api_url": URL,
        "api_key_env": "NV_K", "protocol": "openai", "capabilities": ["text"], "priority": 1}]))
    router = ProviderRouter.from_env()

    async def post(url, headers, payload):
        return True, _reply(obj), 200, "", None, None

    monkeypatch.setattr(llm_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(llm_parser, "_post_with_retries", post)
    monkeypatch.setattr(llm_parser, "router_enabled", lambda: True)


def _run(text="x"):
    return asyncio.run(parsing_manager.ParsingManager(user_id=1, text=text, ai_only=True).analyze())


MARKET = {"asset": "BTCUSDT", "side": "LONG", "entry": None, "entry_kind": "MARKET", "stop_loss": 59000,
          "targets": [61000, 62000], "message_kind": "SIGNAL"}


def test_market_entry_with_null_entry_succeeds_and_serializes(monkeypatch):
    _setup(monkeypatch, MARKET)
    out = _run()
    assert out["status"] == "success" and out["parser_path_used"] == "llm"
    assert out["data"]["entry"] is None and out["data"]["entry_kind"] == "MARKET"
    payload = _serialize_data_for_response(out["data"])
    assert payload["entry"] is None
    assert ParsedDataResponse(**payload).entry is None


def test_market_entry_key_absent_is_also_accepted(monkeypatch):
    obj = {k: v for k, v in MARKET.items() if k != "entry"}
    _setup(monkeypatch, obj)
    out = _run()
    assert out["status"] == "success" and out["data"]["entry"] is None


def test_null_entry_without_market_kind_is_partial_not_rejected_whole(monkeypatch):
    # Root cause 2026-12-21: the stated stop/targets survive a missing entry, named for review.
    _setup(monkeypatch, {**MARKET, "entry_kind": "LIMIT"})
    out = _run()
    assert out["status"] == "success" and out["data"]["entry"] is None
    _setup(monkeypatch, {**MARKET, "entry_kind": None})
    assert _run()["status"] == "success"


def test_market_entry_without_stop_loss_is_partial_not_rejected_whole(monkeypatch):
    _setup(monkeypatch, {**MARKET, "stop_loss": None})
    out = _run()
    assert out["status"] == "success" and out["data"]["stop_loss"] is None


def test_market_with_a_stated_entry_keeps_it_and_the_geometry_check(monkeypatch):
    _setup(monkeypatch, {**MARKET, "entry": 60000, "stop_loss": 61000})  # LONG with stop above entry: named flag, reading travels on
    out = _run()
    assert out["status"] == "success"
    assert str(out["data"]["entry"]) == "60000"
    assert "GEOMETRY_LONG_STOP_NOT_BELOW_ENTRY" in out["data"].get("review_flags", [])


def test_prompt_no_longer_contradicts_market_entry():
    p = llm_parser.SYSTEM_PROMPT_TEXT
    assert 'set "entry_kind": "MARKET" and "entry": null' in p
    assert "null when absent (partial plan) or entry is at the current price" in p
    assert "Never invent an entry price" in p
