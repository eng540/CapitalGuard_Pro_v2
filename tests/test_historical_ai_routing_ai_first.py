"""AI-primary text routing (route_text_ai_first): model first, deterministic validation, rules fallback.

Owner direction 2026-11-30: AI is the primary engine for understanding; deterministic checks validate its
output and the local parser is the explicit fallback on provider failure or unusable output. A complete local
signal is never silently dropped on the model's word, and a provider failure is never reported as "no signal".
"""
import asyncio
from decimal import Decimal

import pytest

from capitalguard.application.services import historical_ai_routing as r
from capitalguard.application.services.historical_parser_service import HistoricalParseResult, HistoricalParserService
from capitalguard.application.services.parsing_service import ParsingService
from capitalguard.infrastructure.db.repository import ParsingRepository

PARSER = HistoricalParserService(ParsingService(ParsingRepository))
SIGNAL = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110\nTP2: 120"
PARTIAL = "BTC long entry 100 sl 90"
NOISE = "TEST ONLY: CG Test Lab private channel verification message. Not a signal."
GOOD = {"status": "success", "data": {"asset": "ETHUSDT", "side": "LONG", "entry": 100, "stop_loss": 90, "targets": [{"price": 110, "close_percent": 50}, {"price": 120, "close_percent": 50}]}}
NO_SIGNAL = {"status": "failed", "data": None}


class Spy:
    def __init__(self, reply=None, exc=None, delay=0.0):
        self.calls, self.reply, self.exc, self.delay = 0, reply, exc, delay

    async def __call__(self, text):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc:
            raise self.exc
        return self.reply


def go(text, ai, deadline=25.0):
    return asyncio.run(r.route_text_ai_first(PARSER.parse(text), text, ai, deadline_seconds=deadline))


def test_ai_is_called_even_when_local_parses_completely():
    s = Spy(GOOD)
    d = go(SIGNAL, s)
    assert s.calls == 1, "AI-primary path must consult the model even on a complete local parse"


def test_ai_success_stages_ai_parsed_and_model_data_wins_on_overlap():
    s = Spy(dict(GOOD, data=dict(GOOD["data"], asset="BTCUSDT")))
    d = go(SIGNAL, s)
    assert (d.outcome, d.stage, d.parser_path) == (r.AI_PARSED, True, "ai_service")
    assert d.data["asset"] == "BTCUSDT" and d.data["entry"] == Decimal("100")
    assert d.data["financial_consistency"]["is_consistent"] is True


def test_ai_conflict_with_complete_local_parse_stages_local_for_review():
    # Local reads BTCUSDT LONG; model insists on ETHUSDT. Neither is silently preferred.
    d = go(SIGNAL, Spy(GOOD))
    assert d.outcome == r.LOCAL_KEPT and d.stage is True
    assert d.failure_class == "AI_LOCAL_CONFLICT"
    assert d.data["asset"] == "BTCUSDT"
    assert d.parser_path != "ai_service"


def test_ai_no_signal_but_local_complete_is_staged_not_dropped():
    d = go(SIGNAL, Spy(NO_SIGNAL))
    assert d.outcome in (r.LOCAL_PARSED, r.LOCAL_KEPT) and d.stage is True
    assert d.failure_class == "AI_NO_SIGNAL_LOCAL_PARSED"
    assert d.data["entry"] is not None


def test_ai_no_signal_with_partial_local_keeps_partial_for_review():
    d = go(PARTIAL, Spy(NO_SIGNAL))
    assert (d.outcome, d.stage) == (r.LOCAL_KEPT, True)
    assert d.failure_class == "AI_NO_SIGNAL"


def test_ai_no_signal_with_nothing_local_is_non_signal():
    d = go(NOISE, Spy(NO_SIGNAL))
    assert (d.outcome, d.stage) == (r.NON_SIGNAL, False)


def test_provider_failure_falls_back_to_complete_local_parse_with_flag():
    s = Spy(exc=r.AiProviderError("transport"))
    d = go(SIGNAL, s)
    assert (d.outcome, d.stage, d.parser_path) == (r.LOCAL_PARSED, True, "shared_normalization_regex")
    assert d.failure_class == "AiProviderError"


def test_provider_failure_with_nothing_local_is_provider_failure_not_non_signal():
    d = go(NOISE, Spy(exc=r.AiProviderError("transport")))
    assert (d.outcome, d.stage) == (r.PROVIDER_FAILURE, False)
    assert d.failure_class == "AiProviderError"


def test_deadline_falls_back_to_partial_local():
    d = go(PARTIAL, Spy(GOOD, delay=2.0), deadline=0.05)
    assert (d.outcome, d.stage) == (r.LOCAL_KEPT, True)
    assert d.failure_class == "AI_DEADLINE"


def test_inconsistent_ai_output_falls_back_to_local():
    bad = {"status": "success", "data": {"asset": "BTCUSDT", "side": "LONG", "entry": 100, "stop_loss": 110, "targets": [{"price": 120, "close_percent": 100}]}}
    d = go(SIGNAL, Spy(bad))
    assert d.outcome == r.LOCAL_PARSED and d.stage is True
    assert d.failure_class == "AI_INCONSISTENT_DATA"


def test_unusable_ai_data_with_nothing_local_is_provider_failure():
    bad = {"status": "success", "data": {"asset": "BTCUSDT", "side": "LONG", "entry": 100, "stop_loss": 90, "targets": []}}
    d = go(NOISE, Spy(bad))
    assert (d.outcome, d.stage) == (r.PROVIDER_FAILURE, False)
    assert d.failure_class == "AI_UNUSABLE_DATA"


def test_failure_error_code_is_provider_failure_class():
    d = go(NOISE, Spy({"status": "error", "error_code": "provider_rate_limited", "data": None}))
    assert (d.outcome, d.stage) == (r.PROVIDER_FAILURE, False)
    assert d.failure_class == "AI_PROVIDER_RATE_LIMITED"


def test_no_ai_configured_delegates_to_legacy_local_first():
    d = go(SIGNAL, None)
    assert (d.outcome, d.stage, d.parser_path) == (r.LOCAL_PARSED, True, "shared_normalization_regex")
    d2 = go(NOISE, None)
    assert (d2.outcome, d2.stage) == (r.NON_SIGNAL, False)


def test_cancellation_is_never_swallowed():
    async def run():
        await r.route_text_ai_first(PARSER.parse(SIGNAL), SIGNAL, Spy(exc=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run())


def test_failure_class_carries_no_provider_text():
    leaky = {"status": "error", "error_code": "llm_unexpected", "message": "secret provider internals", "data": None}
    d = go(NOISE, Spy(leaky))
    assert d.failure_class == "AI_LLM_UNEXPECTED"
    assert "secret" not in str(d)
