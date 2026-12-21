"""Root cause 2026-12-21: a complete plan (hashtag asset/side, entry zone from current price,
daily-close stop, dash targets) was rejected whole as "no signal". One route's content verdict
ended the reading, a missing/conditional field voided the rest, and no suspect check existed."""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from services import llm_parser  # noqa: E402
from services.provider_router import ProviderRouter  # noqa: E402

TEXT = "#ETH\n#Short\nمناطق الدخول من السعر الحالي الى سعر 3083\nايقاف خسارة اغلاق يوم اعلى 3100\nالهدف 2900-2800-2700"
READING = {"asset": "ETH", "market": None, "side": "SHORT", "entry": None, "entry_high": 3083,
           "stop_loss": 3100, "stop_close": "1d", "targets": [2900, 2800, 2700],
           "message_kind": "SIGNAL", "entry_kind": "ZONE", "event_kind": "INITIAL",
           "values_basis": "STATED", "signal_count": 1}


def _router(monkeypatch, n=2):
    monkeypatch.setenv("NV_K", "k-test")
    monkeypatch.setenv("AI_MODEL_ROUTES", json.dumps([
        {"name": f"r{i}", "provider": "nvidia", "model": f"m{i}",
         "api_url": "https://integrate.api.nvidia.com/v1/chat/completions", "api_key_env": "NV_K",
         "protocol": "openai", "capabilities": ["text"], "priority": 10 * (i + 1)} for i in range(n)]))
    return ProviderRouter.from_env()


def _body(content):
    return {"choices": [{"message": {"content": content}}]}


def test_plan_suspect_classification_only():
    assert llm_parser.plan_suspect(TEXT)
    assert not llm_parser.plan_suspect("good morning everyone")
    assert not llm_parser.plan_suspect("BTC rose 5% to 90000 today, nice")


def test_suspect_no_signal_fails_over_to_next_route(monkeypatch):
    router = _router(monkeypatch)
    bodies = {"m0": _body(json.dumps({"error": "Missing data"})), "m1": _body(json.dumps(READING))}
    calls = []

    async def post(url, headers, payload):
        calls.append(payload["model"])
        return True, bodies[payload["model"]], 200, "", None, None

    monkeypatch.setattr(llm_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(llm_parser, "_post_with_retries", post)
    out = asyncio.run(llm_parser._parse_with_configured_routes(TEXT))
    assert calls == ["m0", "m1"]
    assert out["asset"] == "ETH" and out["side"] == "SHORT"
    assert out["entry"] is None and out["entry_high"] == 3083
    assert out["stop_loss"] == 3100 and out["stop_close"] == "1d"
    assert [t["price"] if isinstance(t, dict) else t for t in out["targets"]] == [2900, 2800, 2700]


def test_all_routes_refusing_a_suspect_plan_is_named_suspect(monkeypatch):
    router = _router(monkeypatch)

    async def post(url, headers, payload):
        return True, _body(json.dumps({"error": "Missing data"})), 200, "", None, None

    monkeypatch.setattr(llm_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(llm_parser, "_post_with_retries", post)
    out = asyncio.run(llm_parser._parse_with_configured_routes(TEXT))
    assert out == {"__error_code__": "no_signal_suspect"}


def test_missing_field_keeps_partial_reading():
    raw = json.dumps({**READING, "entry_kind": "LIMIT", "entry": None})
    verdict, parsed = llm_parser._classify_llm_output(raw)
    assert verdict == "ok" and parsed["asset"] == "ETH" and parsed["entry"] is None
    assert parsed["stop_loss"] == 3100


def test_prompt_carries_the_patterns():
    prompt = llm_parser.SYSTEM_PROMPT_TEXT
    assert "مناطق الدخول من السعر الحالي" in prompt
    assert "اغلاق يوم اعلى" in prompt
    assert "2900-2800-2700" in prompt
    assert "Partial plans are still plans" in prompt


def test_core_hydrate_keeps_partial_and_zone():
    from capitalguard.application.services.historical_ai_routing import _hydrate
    out = _hydrate({**READING, "targets": [{"price": t, "close_percent": 0} for t in READING["targets"]]})
    assert out["asset"] == "ETHUSDT" and out["side"] == "SHORT" and out["entry"] is None
    assert out["entry_high"] == 3083 and out["stop_close"] == "1d"
    partial = _hydrate({"asset": "ETH", "side": "SHORT", "entry": 3000, "stop_loss": None, "targets": []})
    assert partial is not None and partial["entry"] == 3000
    assert _hydrate({"asset": None, "side": None, "entry": None, "stop_loss": None, "targets": []}) is None
