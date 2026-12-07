"""A message with two trade plans is rejected with a clear reply, never answered with the first plan (measured: the
model returned the first of two plans, labelled SIGNAL, and the second was dropped silently). Offline, fakes only."""
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from services import llm_parser, parsing_manager  # noqa: E402
from services.provider_router import ProviderRouter  # noqa: E402

URL = "https://integrate.api.nvidia.com/v1/chat/completions"
PLAN = {"asset": "BTCUSDT", "side": "LONG", "entry": 60000, "stop_loss": 59000, "targets": [61000], "message_kind": "SIGNAL"}


def _setup(monkeypatch, obj):
    monkeypatch.setenv("NV_K", "k-test")
    monkeypatch.setenv("AI_MODEL_ROUTES", json.dumps([{"name": "r1", "provider": "nvidia", "model": "m1", "api_url": URL,
        "api_key_env": "NV_K", "protocol": "openai", "capabilities": ["text"], "priority": 1}]))
    router = ProviderRouter.from_env()

    async def post(url, headers, payload):
        return True, {"choices": [{"message": {"content": json.dumps(obj)}}]}, 200, "", None, None

    monkeypatch.setattr(llm_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(llm_parser, "_post_with_retries", post)
    monkeypatch.setattr(llm_parser, "router_enabled", lambda: True)
    return router


def _run():
    return asyncio.run(parsing_manager.ParsingManager(user_id=1, text="x", ai_only=True).analyze())


def test_two_signals_answer_is_multiple_signals_not_the_first_plan(monkeypatch):
    _setup(monkeypatch, {**PLAN, "signal_count": 2})
    out = _run()
    assert out["status"] == "error" and out["error_code"] == "multiple_signals" and not out.get("data")


def test_string_count_two_is_also_multiple(monkeypatch):
    _setup(monkeypatch, {**PLAN, "signal_count": "2"})
    assert _run()["error_code"] == "multiple_signals"


def test_single_or_unstated_count_still_parses(monkeypatch):
    for extra in ({"signal_count": 1}, {}, {"signal_count": None}, {"signal_count": 0}):
        _setup(monkeypatch, {**PLAN, **extra})
        out = _run()
        assert out["status"] == "success" and out["data"]["asset"] == "BTCUSDT", extra


def test_multiple_signals_does_not_feed_the_provider_circuit(monkeypatch):
    router = _setup(monkeypatch, {**PLAN, "signal_count": 3})
    calls = {"failure": 0}
    orig = router.record_failure
    monkeypatch.setattr(router, "record_failure", lambda *a, **k: calls.__setitem__("failure", calls["failure"] + 1) or orig(*a, **k))
    assert _run()["error_code"] == "multiple_signals" and calls["failure"] == 0


def test_prompt_asks_for_signal_count():
    p = llm_parser.SYSTEM_PROMPT_TEXT
    assert '"signal_count"' in p and "Never merge two plans into one" in p


# ---- bot side ----
def test_bot_routing_maps_multiple_signals_to_a_non_signal_verdict_with_its_own_class():
    from capitalguard.application.services.historical_ai_routing import NON_SIGNAL, NO_LOCAL, route_text_ai_first

    async def ai_call(text):
        return {"status": "error", "data": None, "parser_path_used": "multiple_signals", "error_code": "multiple_signals"}

    d = asyncio.run(route_text_ai_first(NO_LOCAL, "two plans", ai_call))
    assert d.outcome == NON_SIGNAL and d.stage is False and d.failure_class == "AI_MULTIPLE_SIGNALS"


def test_bot_reply_for_multiple_signals_is_specific_and_saves_nothing():
    from capitalguard.application.services.historical_ai_routing import NON_SIGNAL
    from capitalguard.interfaces.telegram.historical_forwarding_handler import _reject_unstaged

    msg = SimpleNamespace(message_id=5, reply_text=AsyncMock())
    asyncio.run(_reject_unstaged(msg, NON_SIGNAL, "AI_MULTIPLE_SIGNALS"))
    text = msg.reply_text.call_args.args[0]
    assert "أكثر من توصية" in text and "لم يُحفظ شيء" in text
    msg2 = SimpleNamespace(message_id=6, reply_text=AsyncMock())
    asyncio.run(_reject_unstaged(msg2, NON_SIGNAL, "AI_NO_SIGNAL"))
    assert "أكثر من توصية" not in msg2.reply_text.call_args.args[0]
