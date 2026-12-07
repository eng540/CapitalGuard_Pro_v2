"""Owner rule (revised): values read off a chart are accepted as 'inferred with evidence'; an ANALYSIS with no basis stays
a non-signal; only a value with no basis at all stays null. Offline, fakes only."""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from services import llm_parser, parsing_manager  # noqa: E402
from services.provider_router import ProviderRouter  # noqa: E402

from capitalguard.application.services.historical_ai_routing import NON_SIGNAL, NO_LOCAL, route_text_ai_first  # noqa: E402

URL = "https://integrate.api.nvidia.com/v1/chat/completions"
DATA = {"asset": "BTCUSDT", "side": "LONG", "entry": 60000, "stop_loss": 59000, "targets": [{"price": 61000, "close_percent": 100}]}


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


def _route(kind, basis):
    d = {**DATA, "message_kind": kind}
    if basis:
        d["values_basis"] = basis

    async def ai_call(text):
        return {"status": "success", "data": d, "parser_path_used": "ai_service"}

    return asyncio.run(route_text_ai_first(NO_LOCAL, "BTC analysis, levels from the chart", ai_call))


def test_ai_service_carries_values_basis_and_drops_unknown_values():
    import main as ai_main

    base = {"asset": "BTCUSDT", "side": "LONG", "entry": 60000, "stop_loss": 59000, "targets": [{"price": 61000, "close_percent": 100}]}
    assert ai_main._serialize_data_for_response({**base, "values_basis": "chart"})["values_basis"] == "CHART"
    assert ai_main._serialize_data_for_response({**base, "values_basis": "GUESSED"})["values_basis"] is None
    assert ai_main._serialize_data_for_response(base)["values_basis"] is None


def test_analysis_with_a_chart_basis_is_staged_and_marked_inferred():
    d = _route("ANALYSIS", "CHART")
    assert d.stage is True and d.data["inferred_from_chart"] is True and d.data["asset"] == "BTCUSDT"


def test_analysis_without_a_basis_stays_a_non_signal():
    d = _route("ANALYSIS", None)
    assert d.outcome == NON_SIGNAL and d.stage is False and d.failure_class == "AI_NON_TRADE_ANALYSIS"
    d2 = _route("ANALYSIS", "STATED")
    assert d2.stage is False and d2.failure_class == "AI_NON_TRADE_ANALYSIS"


def test_a_chart_basis_never_rescues_a_test_or_showcase_post():
    for kind in ("TEST", "SHOWCASE"):
        d = _route(kind, "CHART")
        assert d.stage is False and d.failure_class == "AI_NON_TRADE_" + kind


def test_a_plain_signal_is_not_marked_inferred():
    d = _route("SIGNAL", "STATED")
    assert d.stage is True and "inferred_from_chart" not in d.data
    d = _route("SIGNAL", "CHART")
    assert d.stage is True and "inferred_from_chart" not in d.data


def test_prompt_defines_values_basis_and_forbids_basisless_prices():
    p = llm_parser.SYSTEM_PROMPT_TEXT
    assert '"values_basis"' in p and "Never invent a\n  price that has no basis" in p
