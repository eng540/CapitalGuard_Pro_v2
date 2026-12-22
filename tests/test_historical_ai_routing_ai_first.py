"""AI-primary text routing (route_text_ai_first): the only reading path.

Owner direction 2026-11-30: AI is the primary engine for understanding; deterministic checks validate its
output. Owner orders 2026-12-02 / 50594998 and 2026-12-05: the local rules reader never produces a decision and
the legacy local-first path is removed — no second reader, no local fallback, no local/AI conflict merge.
A provider failure is never reported as "no signal".
"""
import asyncio
from decimal import Decimal

import pytest

from capitalguard.application.services import historical_ai_routing as r
from capitalguard.application.services.historical_parser_service import HistoricalParserService
from capitalguard.application.services.parsing_service import ParsingService
from capitalguard.infrastructure.db.repository import ParsingRepository

PARSER = HistoricalParserService(ParsingService(ParsingRepository))
SIGNAL = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110\nTP2: 120"
PARTIAL = "BTC long entry 100 sl 90"
NOISE = "TEST ONLY: CG Test Lab private channel verification message. Not a signal."
GOOD = {"status": "success", "data": {"asset": "ETHUSDT", "side": "LONG", "entry": 100, "stop_loss": 90, "targets": [{"price": 110, "close_percent": 50}, {"price": 120, "close_percent": 50}]}}
NO_SIGNAL = {"status": "error", "error_code": "no_signal", "data": None}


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
    return asyncio.run(r.route_text_ai_first(PARSER.evidence(text), text, ai, deadline_seconds=deadline))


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


def test_ai_no_signal_with_complete_local_parse_is_not_rescued():
    d = go(SIGNAL, Spy(NO_SIGNAL))
    assert (d.outcome, d.stage) == (r.NON_SIGNAL, False)
    assert d.failure_class == "AI_NO_SIGNAL"  # owner 50594998: the local reader never rescues


def test_ai_no_signal_with_partial_local_is_not_rescued():
    d = go(PARTIAL, Spy(NO_SIGNAL))
    assert (d.outcome, d.stage) == (r.NON_SIGNAL, False)
    assert d.failure_class == "AI_NO_SIGNAL"


def test_ai_no_signal_with_nothing_local_is_non_signal():
    d = go(NOISE, Spy(NO_SIGNAL))
    assert (d.outcome, d.stage) == (r.NON_SIGNAL, False)


def test_provider_failure_with_complete_local_parse_is_not_rescued():
    s = Spy(exc=r.AiProviderError("transport"))
    d = go(SIGNAL, s)
    assert (d.outcome, d.stage) == (r.PROVIDER_FAILURE, False)
    assert d.failure_class == "AiProviderError"


def test_provider_failure_with_nothing_local_is_provider_failure_not_non_signal():
    d = go(NOISE, Spy(exc=r.AiProviderError("transport")))
    assert (d.outcome, d.stage) == (r.PROVIDER_FAILURE, False)
    assert d.failure_class == "AiProviderError"


def test_deadline_is_a_provider_failure_never_a_local_fallback():
    d = go(PARTIAL, Spy(GOOD, delay=2.0), deadline=0.05)
    assert (d.outcome, d.stage) == (r.PROVIDER_FAILURE, False)
    assert d.failure_class == "AI_DEADLINE"


def test_inconsistent_ai_output_is_kept_and_flagged_never_a_provider_failure():
    bad = {"status": "success", "data": {"asset": "BTCUSDT", "side": "LONG", "entry": 100, "stop_loss": 110, "targets": [{"price": 120, "close_percent": 100}]}}
    d = go(SIGNAL, Spy(bad))
    assert d.outcome == r.AI_PARSED and d.stage is True
    assert "LONG_STOP_MUST_BE_BELOW_ENTRY" in d.data["review_flags"]


def test_partial_ai_data_is_kept_for_review_not_rejected_whole():
    # Root cause 2026-12-21: one missing element voided the whole reading. A partial plan
    # (asset/direction/entry/stop, no targets yet) is staged partial for review instead.
    bad = {"status": "success", "data": {"asset": "BTCUSDT", "side": "LONG", "entry": 100, "stop_loss": 90, "targets": []}}
    d = go(NOISE, Spy(bad))
    assert (d.outcome, d.stage) == (r.AI_PARSED, True)
    assert d.data["entry"] == 100 and d.data["targets"] == []


def test_failure_error_code_is_provider_failure_class():
    d = go(NOISE, Spy({"status": "error", "error_code": "provider_rate_limited", "data": None}))
    assert (d.outcome, d.stage) == (r.PROVIDER_FAILURE, False)
    assert d.failure_class == "AI_PROVIDER_RATE_LIMITED"


def test_no_ai_configured_is_a_provider_failure_never_silent():
    d = go(SIGNAL, None)
    assert (d.outcome, d.stage, d.failure_class) == (r.PROVIDER_FAILURE, False, "AI_NOT_CONFIGURED")
    d2 = go(NOISE, None)
    assert (d2.outcome, d2.stage, d2.failure_class) == (r.PROVIDER_FAILURE, False, "AI_NOT_CONFIGURED")


def test_cancellation_is_never_swallowed():
    async def run():
        await r.route_text_ai_first(PARSER.evidence(SIGNAL), SIGNAL, Spy(exc=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run())


def test_failure_class_carries_no_provider_text():
    leaky = {"status": "error", "error_code": "llm_unexpected", "message": "secret provider internals", "data": None}
    d = go(NOISE, Spy(leaky))
    assert d.failure_class == "AI_LLM_UNEXPECTED"
    assert "secret" not in str(d)


def _reply(**over):
    data = {"asset": "BTCUSDT", "side": "LONG", "entry": 100, "stop_loss": 90,
            "targets": [{"price": 110, "close_percent": 50}, {"price": 120, "close_percent": 50}]}
    data.update(over)
    return {"status": "success", "data": data}


# --- single record: the model's reading is the record; the local reading never merges or overrides ---

def test_model_reading_fills_gaps_in_a_partial_local_parse():
    # Partial local observed entry=100/sl=90 and no targets; the model agrees on both and supplies targets.
    d = go(PARTIAL, Spy(_reply()))
    assert d.outcome == r.AI_PARSED and d.parser_path == "ai_service"
    assert d.data["entry"] == Decimal("100") and d.data["stop_loss"] == Decimal("90")
    assert [t["price"] for t in d.data["targets"]] == [Decimal("110"), Decimal("120")]
    assert d.conflicts == () and d.ai_candidate is None


def test_model_reading_with_more_targets_than_the_local_parse_is_the_record():
    partial_tps = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110"
    d = go(partial_tps, Spy(_reply()))
    assert d.outcome == r.AI_PARSED
    assert [t["price"] for t in d.data["targets"]] == [Decimal("110"), Decimal("120")]


def test_model_reading_is_the_single_record_even_when_it_disagrees_with_the_local_parse():
    # The local parser reads SIGNAL's prices; the model reads a different scale. Single record: the model's
    # reading stands as is (no conflict branch, no local staging); verification is the gate/contract's job.
    higher = _reply(entry=200, stop_loss=190, targets=[{"price": 210, "close_percent": 50}, {"price": 220, "close_percent": 50}])
    d = go(SIGNAL, Spy(higher))
    assert d.outcome == r.AI_PARSED and d.parser_path == "ai_service"
    assert d.data["entry"] == Decimal("200") and d.conflicts == ()


def test_default_allocation_pattern_is_a_gap_the_model_fills():
    d = go(SIGNAL, Spy(_reply()))
    assert d.outcome == r.AI_PARSED
    assert [t["close_percent"] for t in d.data["targets"]] == [50.0, 50.0]


# --- F3: provider-controlled non-finite numerics never crash intake ---

def test_nan_close_percent_is_safely_rejected_with_complete_local():
    # Owner 50594998: no local rescue. Reviewer probe P1: decimal.InvalidOperation used to escape uncaught.
    d = go(SIGNAL, Spy(_reply(targets=[{"price": 110, "close_percent": float("nan")}])))
    assert d.outcome == r.PROVIDER_FAILURE and d.stage is False
    assert d.failure_class == "AI_UNUSABLE_DATA"


def test_nan_close_percent_with_nothing_local_is_provider_failure_not_crash():
    d = go(NOISE, Spy(_reply(targets=[{"price": 110, "close_percent": float("nan")}])))
    assert (d.outcome, d.stage) == (r.PROVIDER_FAILURE, False)
    assert d.failure_class == "AI_UNUSABLE_DATA"


def test_inf_close_percent_is_safely_rejected():
    d = go(SIGNAL, Spy(_reply(targets=[{"price": 110, "close_percent": "1e999"}])))
    assert d.outcome == r.PROVIDER_FAILURE and d.stage is False
    assert d.failure_class in ("AI_UNUSABLE_DATA", "AI_INCONSISTENT_DATA")


def test_nan_entry_is_safely_rejected():
    # An explicitly stated unusable number is not an absent field.
    d = go(NOISE, Spy(_reply(entry="NaN")))
    assert (d.outcome, d.stage) == (r.PROVIDER_FAILURE, False)
    assert d.failure_class == "AI_UNUSABLE_DATA"


def test_consistency_check_raising_is_treated_as_inconsistent_never_crashes():
    class RaisingConsistency:
        def check(self, **kwargs):
            raise ArithmeticError("non-finite slipped through")

    d = asyncio.run(r.route_text_ai_first(PARSER.evidence(SIGNAL), SIGNAL, Spy(_reply()), consistency=RaisingConsistency()))
    assert d.outcome == r.PROVIDER_FAILURE and d.stage is False
    assert d.failure_class == "AI_INCONSISTENT_DATA"



def _marked_targets(text):
    """Stage 8: share-marker evidence marking only (no local reading)."""
    from capitalguard.application.services.parsing_service import ParsingService
    from capitalguard.infrastructure.db.repository import ParsingRepository
    tokens = PARSER.evidence(text).data["target_tokens"]
    return ParsingService(ParsingRepository)._parse_targets_list(tokens, mark_observed=True)

# --- parser provenance pins (the parser still records what the source states; routing never re-decides it) ---

def test_parser_emits_pct_observed_marker():
    assert [t.get("pct_observed") for t in _marked_targets("BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 @ 40\nTP2: 120")] == [True, False]


def test_explicit_at_zero_with_bare_second_target_marks_observed():
    # Reviewer B2: "@ 0" was zero-flattened by the price helper and mis-marked unobserved.
    text = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 @ 0\nTP2: 120"
    assert [t.get("pct_observed") for t in _marked_targets(text)] == [True, False]


def test_explicit_at_zero_point_zero_is_observed():
    assert [t.get("pct_observed") for t in _marked_targets("BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 @ 0.0\nTP2: 120 @ 100")] == [True, True]


def test_typed_but_unparseable_marker_is_marked_observed_and_sanitized():
    # "@ abc" cannot be read; it must not silently become a fillable gap (value sanitized to 0.0).
    text = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 @ abc\nTP2: 120 @ 100"
    marked = _marked_targets(text)
    assert [t.get("pct_observed") for t in marked] == [True, True]
    assert marked[0]["close_percent"] == 0.0


def test_percentage_marker_values_unchanged_for_valid_inputs():
    # Live-compatibility pin: values for valid markers are identical to the pre-provenance parser.
    assert [t["close_percent"] for t in _marked_targets("BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 @ 30\nTP2: 120 @ 70")] == [30.0, 70.0]
    assert _marked_targets("BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 @ 150\nTP2: 120 @ 100")[0]["close_percent"] == 0.0


def test_bare_percent_tokens_are_recorded_as_unbound():
    text = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 30%\nTP2: 120 70%"
    assert PARSER.evidence(text).data["unbound_pct_tokens"] == [30.0, 70.0]


def test_at_marker_and_pnl_percentages_are_not_unbound_tokens():
    p = PARSER.evidence
    assert p("BTCUSDT LONG entry 100 sl 90 tp1 110 @ 30% tp2 120 @ 70%").data["unbound_pct_tokens"] == []
    assert p("BTCUSDT LONG entry 100 sl 90 tp1 110 tp2 120 PNL +5.2%").data["unbound_pct_tokens"] == []
    assert p("BTCUSDT LONG entry 100 sl 90 tp1 110 tp2 120").data["unbound_pct_tokens"] == []


def test_source_stated_bare_percent_allocation_is_the_record():
    text = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 30%\nTP2: 120 70%"
    targets = [{"price": 110, "close_percent": 30}, {"price": 120, "close_percent": 70}]
    d = go(text, Spy(_reply(targets=targets)))
    assert d.outcome == r.AI_PARSED
    assert [t["close_percent"] for t in d.data["targets"]] == [30.0, 70.0]


def test_repeated_source_tokens_can_state_repeated_values():
    text = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 50%\nTP2: 120 50%"
    targets = [{"price": 110, "close_percent": 50}, {"price": 120, "close_percent": 50}]
    d = go(text, Spy(_reply(targets=targets)))
    assert d.outcome == r.AI_PARSED and d.conflicts == ()


def test_unread_number_blocks_the_record_and_the_card_says_so():
    from capitalguard.application.services import historical_ai_first_adapter as a
    rec = {"mode": "AI_FIRST", "unread_numbers": ["2."]}
    codes = [c for c, _ in a.blockers(rec)]
    assert "UNREAD" in codes
    assert any("لم تحمله القراءة" in line for line in a.review_reason_lines(rec))
