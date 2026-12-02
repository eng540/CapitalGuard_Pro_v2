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
    assert (d.outcome, d.stage) == (r.NON_SIGNAL, False)
    assert d.failure_class == "AI_NO_SIGNAL"  # owner 50594998: the local reader never rescues


def test_ai_no_signal_with_partial_local_keeps_partial_for_review():
    d = go(PARTIAL, Spy(NO_SIGNAL))
    assert (d.outcome, d.stage) == (r.NON_SIGNAL, False)
    assert d.failure_class == "AI_NO_SIGNAL"


def test_ai_no_signal_with_nothing_local_is_non_signal():
    d = go(NOISE, Spy(NO_SIGNAL))
    assert (d.outcome, d.stage) == (r.NON_SIGNAL, False)


def test_provider_failure_falls_back_to_complete_local_parse_with_flag():
    s = Spy(exc=r.AiProviderError("transport"))
    d = go(SIGNAL, s)
    assert (d.outcome, d.stage) == (r.PROVIDER_FAILURE, False)
    assert d.failure_class == "AiProviderError"


def test_provider_failure_with_nothing_local_is_provider_failure_not_non_signal():
    d = go(NOISE, Spy(exc=r.AiProviderError("transport")))
    assert (d.outcome, d.stage) == (r.PROVIDER_FAILURE, False)
    assert d.failure_class == "AiProviderError"


def test_deadline_falls_back_to_partial_local():
    d = go(PARTIAL, Spy(GOOD, delay=2.0), deadline=0.05)
    assert (d.outcome, d.stage) == (r.PROVIDER_FAILURE, False)
    assert d.failure_class == "AI_DEADLINE"


def test_inconsistent_ai_output_falls_back_to_local():
    bad = {"status": "success", "data": {"asset": "BTCUSDT", "side": "LONG", "entry": 100, "stop_loss": 110, "targets": [{"price": 120, "close_percent": 100}]}}
    d = go(SIGNAL, Spy(bad))
    assert d.outcome == r.PROVIDER_FAILURE and d.stage is False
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


def _reply(**over):
    data = {"asset": "BTCUSDT", "side": "LONG", "entry": 100, "stop_loss": 90,
            "targets": [{"price": 110, "close_percent": 50}, {"price": 120, "close_percent": 50}]}
    data.update(over)
    return {"status": "success", "data": data}


# A consistent reply whose prices all disagree with SIGNAL (local 100/90/110/120): model reads a different scale.
HIGHER = _reply(entry=200, stop_loss=190, targets=[{"price": 210, "close_percent": 50}, {"price": 220, "close_percent": 50}])


# --- F1: numeric entry/SL/TP disagreement is a flagged conflict, never a silent AI override ---

def test_entry_disagreement_with_complete_local_is_flagged_conflict_not_silent_override():
    # Reviewer probe F1: local complete signal entry=100, AI reply entry=200, same asset/side.
    d = go(SIGNAL, Spy(HIGHER))
    assert d.outcome == r.LOCAL_KEPT and d.stage is True
    assert d.failure_class == "AI_LOCAL_CONFLICT"
    assert d.data["entry"] == Decimal("100"), "staged data must remain the local reading"
    assert "entry" in d.conflicts


def test_stop_disagreement_with_complete_local_is_flagged_conflict():
    d = go(SIGNAL, Spy(_reply(stop_loss=95, targets=[{"price": 110, "close_percent": 50}, {"price": 120, "close_percent": 50}])))
    assert d.outcome == r.LOCAL_KEPT and d.failure_class == "AI_LOCAL_CONFLICT"
    assert "stop_loss" in d.conflicts


def test_target_price_disagreement_is_flagged_conflict():
    d = go(SIGNAL, Spy(_reply(targets=[{"price": 115, "close_percent": 50}, {"price": 125, "close_percent": 50}])))
    assert d.outcome == r.LOCAL_KEPT and d.failure_class == "AI_LOCAL_CONFLICT"
    assert "targets" in d.conflicts


def test_price_disagreement_with_partial_local_is_conflict_not_silent_override():
    # Partial local observed entry=100; the model may not silently replace it even though local is incomplete.
    d = go(PARTIAL, Spy(HIGHER))
    assert d.outcome == r.LOCAL_KEPT and d.stage is True
    assert d.failure_class == "AI_LOCAL_CONFLICT"
    assert d.data["entry"] == Decimal("100")
    assert "entry" in d.conflicts


def test_observed_fields_agreeing_model_fills_gaps():
    # Partial local observed entry=100/sl=90 and no targets; the model agrees on both and supplies targets.
    d = go(PARTIAL, Spy(_reply()))
    assert d.outcome == r.AI_PARSED and d.parser_path == "ai_service"
    assert d.data["entry"] == Decimal("100") and d.data["stop_loss"] == Decimal("90")
    assert [t["price"] for t in d.data["targets"]] == [Decimal("110"), Decimal("120")], "model targets fill the gap"
    assert d.data["raw_text"] == PARTIAL, "local-only fields survive the merge (merge-direction pin)"
    assert d.conflicts == () and d.ai_candidate is None


def test_local_targets_that_are_a_subset_of_model_targets_are_not_a_conflict():
    partial_tps = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110"
    d = go(partial_tps, Spy(_reply()))
    assert d.outcome == r.AI_PARSED
    assert [t["price"] for t in d.data["targets"]] == [Decimal("110"), Decimal("120")]


# --- F2: a conflict retains both candidate interpretations with provenance ---

def test_conflict_retains_model_candidate_values_with_provenance():
    d = go(SIGNAL, Spy(HIGHER))
    assert d.ai_candidate is not None, "the model's reading must not be dropped"
    assert d.ai_candidate["entry"] == Decimal("200") and d.ai_candidate["asset"] == "BTCUSDT"
    assert "entry" in d.conflicts
    assert d.data["entry"] == Decimal("100"), "staged local reading unchanged"


def test_asset_conflict_retains_model_candidate_and_names_fields():
    d = go(SIGNAL, Spy(_reply(asset="ETHUSDT")))
    assert d.outcome == r.LOCAL_KEPT and d.failure_class == "AI_LOCAL_CONFLICT"
    assert d.ai_candidate is not None and d.ai_candidate["asset"] == "ETHUSDT"
    assert "asset" in d.conflicts
    assert d.data["asset"] == "BTCUSDT"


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
    d = go(NOISE, Spy(_reply(entry="NaN")))
    assert (d.outcome, d.stage) == (r.PROVIDER_FAILURE, False)
    assert d.failure_class == "AI_UNUSABLE_DATA"


def test_legacy_route_text_nan_close_percent_never_crashes():
    # Reviewer probe P1b: the inherited hole in legacy route_text is closed by the shared hydration guard.
    d = asyncio.run(r.route_text(PARSER.parse(PARTIAL), PARTIAL, Spy(_reply(targets=[{"price": 110, "close_percent": float("nan")}]))))
    assert d.outcome == r.LOCAL_KEPT and d.stage is True
    assert d.failure_class == "AI_UNUSABLE_DATA"


def test_consistency_check_raising_is_treated_as_inconsistent_never_crashes():
    class RaisingConsistency:
        def check(self, **kwargs):
            raise ArithmeticError("non-finite slipped through")

    d = asyncio.run(r.route_text_ai_first(PARSER.parse(SIGNAL), SIGNAL, Spy(_reply()), consistency=RaisingConsistency()))
    assert d.outcome == r.PROVIDER_FAILURE and d.stage is False
    assert d.failure_class == "AI_INCONSISTENT_DATA"
    d2 = asyncio.run(r.route_text(PARSER.parse(NOISE), NOISE, Spy(_reply()), consistency=RaisingConsistency()))
    assert (d2.outcome, d2.stage) == (r.PROVIDER_FAILURE, False)
    assert d2.failure_class == "AI_INCONSISTENT_DATA"


# --- r3: allocation disagreement and partial-local identity are conflicts, never silent merges ---

def _local(parse_status, data, path="test_harness"):
    from types import SimpleNamespace
    return SimpleNamespace(parse_status=parse_status, parser_path=path, data=data)


OBSERVED_5050 = {"asset": "BTCUSDT", "side": "LONG", "entry": Decimal("100"), "stop_loss": Decimal("90"),
                 "targets": [{"price": Decimal("110"), "close_percent": 50.0, "pct_observed": True},
                             {"price": Decimal("120"), "close_percent": 50.0, "pct_observed": True}]}


def test_observed_allocation_disagreement_is_flagged_conflict():
    # An intake source that DID observe a 50/50 allocation vs the model's 0/100: financial outcomes differ,
    # so both candidates are preserved for review rather than the model silently winning.
    reply = _reply(targets=[{"price": 110, "close_percent": 0}, {"price": 120, "close_percent": 100}])
    d = asyncio.run(r.route_text_ai_first(_local("PARSED", OBSERVED_5050), "x", Spy(reply)))
    assert d.outcome == r.LOCAL_KEPT and d.failure_class == "AI_LOCAL_CONFLICT"
    assert "close_percent" in d.conflicts
    assert d.ai_candidate["targets"][1]["close_percent"] == 100.0
    assert d.data["targets"][0]["close_percent"] == 50.0


def test_observed_allocation_agreement_is_not_a_conflict():
    d = asyncio.run(r.route_text_ai_first(_local("PARSED", OBSERVED_5050), "x", Spy(_reply())))
    assert d.outcome == r.AI_PARSED and d.conflicts == ()
    assert [t["close_percent"] for t in d.data["targets"]] == [50.0, 50.0]


def test_default_allocation_pattern_is_a_gap_the_model_fills():
    # No "@ N" markers in the source text: the parser's 0/100 convention is pct_observed=False (unobserved),
    # so the model's 50/50 allocation fills the gap without a conflict (accepted r1/r2 behavior pinned).
    d = go(SIGNAL, Spy(_reply()))
    assert d.outcome == r.AI_PARSED and "close_percent" not in d.conflicts
    assert [t["close_percent"] for t in d.data["targets"]] == [50.0, 50.0]


# --- r4: real parser-to-routing provenance regressions ("@ N" is the ONLY percent syntax the parser reads) ---

def test_explicit_at_0_100_is_conflict_protected_not_replaced():
    # Reviewer W1: user typed "@ 0" and "@ 100" explicitly; the model's 50/50 must not silently replace them.
    text = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 @ 0\nTP2: 120 @ 100"
    d = go(text, Spy(_reply()))
    assert d.outcome == r.LOCAL_KEPT and d.failure_class == "AI_LOCAL_CONFLICT"
    assert "close_percent" in d.conflicts
    assert [t["close_percent"] for t in d.data["targets"]] == [0.0, 100.0]
    assert d.ai_candidate["targets"][0]["close_percent"] == 50.0


def test_explicit_at_100_single_target_vs_model_split_is_conflict():
    # Reviewer W2: user typed a full close at one target; the model splitting into 50/50 is a conflict.
    text = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 @ 100"
    d = go(text, Spy(_reply()))
    assert d.outcome == r.LOCAL_KEPT and d.failure_class == "AI_LOCAL_CONFLICT"
    assert "close_percent" in d.conflicts
    assert d.data["targets"][0]["close_percent"] == 100.0


def test_explicit_at_30_70_disagreement_is_conflict_and_agreement_is_not():
    text = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 @ 30\nTP2: 120 @ 70"
    d = go(text, Spy(_reply()))
    assert d.outcome == r.LOCAL_KEPT and "close_percent" in d.conflicts
    agree = _reply(targets=[{"price": 110, "close_percent": 30}, {"price": 120, "close_percent": 70}])
    d2 = go(text, Spy(agree))
    assert d2.outcome == r.AI_PARSED and d2.conflicts == ()


def test_bare_percent_tokens_are_recorded_and_model_5050_is_a_conflict_not_a_silent_fill():
    # Phase 1 bare-% gate (replaces the r4 "ignored and gap-fillable" pin): bare "30%" is source evidence the
    # parser cannot bind to a target. It is recorded as unbound_pct_tokens; a model allocation the source does
    # not state is a reviewable conflict, never a silent fill.
    text = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 30%\nTP2: 120 70%"
    assert PARSER.parse(text).data["unbound_pct_tokens"] == [30.0, 70.0]
    d = go(text, Spy(_reply()))
    assert d.outcome == r.LOCAL_KEPT and d.failure_class == "AI_LOCAL_CONFLICT"
    assert "close_percent_unbound" in d.conflicts
    assert d.data["raw_text"] == text and d.ai_candidate["targets"][0]["close_percent"] == 50.0


def test_unknown_provenance_is_conflict_protected_never_presumed_default():
    # Structured/legacy intake without the pct_observed marker: 0/100 here may be explicitly typed source data.
    unknown = _local("PARSED", {"asset": "BTCUSDT", "side": "LONG", "entry": Decimal("100"), "stop_loss": Decimal("90"),
                                "targets": [{"price": Decimal("110"), "close_percent": 0.0},
                                            {"price": Decimal("120"), "close_percent": 100.0}]})
    d = asyncio.run(r.route_text_ai_first(unknown, "x", Spy(_reply())))
    assert d.outcome == r.LOCAL_KEPT and d.failure_class == "AI_LOCAL_CONFLICT"
    assert "close_percent" in d.conflicts


def test_parser_emits_pct_observed_marker():
    parsed = PARSER.parse("BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 @ 40\nTP2: 120")
    assert [t.get("pct_observed") for t in parsed.data["targets"]] == [True, False]


# --- r5: typed zero and typed-invalid markers are observed, never silently fillable ---

def test_explicit_at_zero_with_bare_second_target_is_conflict():
    # Reviewer B2: "@ 0" was zero-flattened by the price helper and mis-marked unobserved; a bare second
    # target (not an explicit @ 100) leaves the defect unmasked.
    text = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 @ 0\nTP2: 120"
    parsed = PARSER.parse(text)
    assert [t.get("pct_observed") for t in parsed.data["targets"]] == [True, False]
    d = go(text, Spy(_reply()))
    assert d.outcome == r.LOCAL_KEPT and d.failure_class == "AI_LOCAL_CONFLICT"
    assert "close_percent" in d.conflicts
    assert d.data["targets"][0]["close_percent"] == 0.0


def test_explicit_at_zero_point_zero_is_observed():
    parsed = PARSER.parse("BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 @ 0.0\nTP2: 120 @ 100")
    assert [t.get("pct_observed") for t in parsed.data["targets"]] == [True, True]


def test_typed_but_unparseable_marker_is_protected_never_fillable():
    # "@ abc" cannot be read; it must not silently become a model-fillable gap (value sanitized to 0.0).
    text = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 @ abc\nTP2: 120 @ 100"
    parsed = PARSER.parse(text)
    assert [t.get("pct_observed") for t in parsed.data["targets"]] == [True, True]
    assert parsed.data["targets"][0]["close_percent"] == 0.0
    d = go(text, Spy(_reply()))
    assert d.outcome == r.LOCAL_KEPT and "close_percent" in d.conflicts


def test_percentage_marker_values_unchanged_for_valid_inputs():
    # Live-compatibility pin: values for valid markers are identical to the pre-provenance parser.
    parsed = PARSER.parse("BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 @ 30\nTP2: 120 @ 70")
    assert [t["close_percent"] for t in parsed.data["targets"]] == [30.0, 70.0]
    parsed2 = PARSER.parse("BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 @ 150\nTP2: 120 @ 100")
    assert parsed2.data["targets"][0]["close_percent"] == 0.0  # out-of-range sanitization kept


def test_partial_local_asset_conflict_blocks_cross_asset_merge():
    # Partial keeper local observed BTCUSDT; the model's ETHUSDT numbers must not merge into it silently.
    d = go(PARTIAL, Spy(_reply(asset="ETHUSDT")))
    assert d.outcome == r.LOCAL_KEPT and d.failure_class == "AI_LOCAL_CONFLICT"
    assert "asset" in d.conflicts
    assert d.data["asset"] == "BTCUSDT"
    assert d.ai_candidate["asset"] == "ETHUSDT"


def test_partial_local_side_conflict_blocks_cross_side_merge():
    short = _reply(side="SHORT", stop_loss=110, targets=[{"price": 90, "close_percent": 100}])
    d = go(PARTIAL, Spy(short))
    assert d.outcome == r.LOCAL_KEPT and d.failure_class == "AI_LOCAL_CONFLICT"
    assert "side" in d.conflicts
    assert d.data["side"] == "LONG"


# --- Phase 1: bare-% gate (source-stated allocation only; model reports, code verifies) ---

def _bare(model_pcts, text="BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 30%\nTP2: 120 70%"):
    targets = [{"price": 110, "close_percent": model_pcts[0]}, {"price": 120, "close_percent": model_pcts[1]}]
    return go(text, Spy(_reply(targets=targets)))


def test_bare_pct_model_allocation_stated_in_source_is_accepted():
    d = _bare([30, 70])
    assert d.outcome == r.AI_PARSED and d.conflicts == ()
    assert [t["close_percent"] for t in d.data["targets"]] == [30.0, 70.0]


def test_bare_pct_order_swapped_allocation_is_still_source_stated():
    # Values stated in the source, binding to targets is the model's reading; code checks the source states them.
    d = _bare([70, 30])
    assert d.outcome == r.AI_PARSED and d.conflicts == ()


def test_bare_pct_unstated_value_is_conflict_even_if_one_value_matches():
    d = _bare([30, 60])  # 60 is neither stated nor a valid remainder
    assert d.outcome == r.LOCAL_KEPT and "close_percent_unbound" in d.conflicts


def test_bare_pct_final_remainder_is_accepted_when_other_allocations_are_stated():
    text = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 30%\nTP2: 120"
    assert PARSER.parse(text).data["unbound_pct_tokens"] == [30.0]
    d = _bare([30, 70], text)
    assert d.outcome == r.AI_PARSED and d.conflicts == ()
    d2 = _bare([40, 60], text)
    assert d2.outcome == r.LOCAL_KEPT and "close_percent_unbound" in d2.conflicts


def test_bare_pct_remainder_not_accepted_when_it_is_not_the_final_target():
    text = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110\nTP2: 120 30%"
    d = _bare([70, 30], text)
    assert d.outcome == r.LOCAL_KEPT and "close_percent_unbound" in d.conflicts


def test_at_marker_and_pnl_percentages_are_not_unbound_tokens():
    p = PARSER.parse
    assert p("BTCUSDT LONG entry 100 sl 90 tp1 110 @ 30% tp2 120 @ 70%").data["unbound_pct_tokens"] == []
    assert p("BTCUSDT LONG entry 100 sl 90 tp1 110 tp2 120 PNL +5.2%").data["unbound_pct_tokens"] == []
    assert p("BTCUSDT LONG entry 100 sl 90 tp1 110 tp2 120").data["unbound_pct_tokens"] == []


def test_no_bare_tokens_leaves_existing_gap_fill_unchanged():
    d = go(SIGNAL, Spy(_reply()))
    assert d.outcome == r.AI_PARSED and "close_percent_unbound" not in d.conflicts


def test_unreadable_unbound_provenance_is_protected():
    data = dict(OBSERVED_5050, unbound_pct_tokens=["abc"])
    data["targets"] = [dict(t, pct_observed=False) for t in OBSERVED_5050["targets"]]
    d = asyncio.run(r.route_text_ai_first(_local("PARSED", data), "x", Spy(_reply())))
    assert d.outcome == r.LOCAL_KEPT and "close_percent_unbound" in d.conflicts


def test_observed_marker_conflict_still_reported_as_close_percent_not_unbound():
    text = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 @ 30\nTP2: 120 70%"
    d = _bare([50, 50], text)
    assert d.outcome == r.LOCAL_KEPT and "close_percent" in d.conflicts
    assert "close_percent_unbound" not in d.conflicts


def test_bare_pct_zero_allocation_is_not_stated_by_the_source():
    d = _bare([0, 100])  # source states 30/70; a 0/100 reading is not source-stated
    assert d.outcome == r.LOCAL_KEPT and "close_percent_unbound" in d.conflicts


def test_gate_applies_only_to_unobserved_targets():
    # Every local target carries an observed marker: the observed-allocation rule governs, not the unbound gate.
    data = dict(OBSERVED_5050, unbound_pct_tokens=[30.0])
    d = asyncio.run(r.route_text_ai_first(_local("PARSED", data), "x", Spy(_reply())))
    assert d.outcome == r.AI_PARSED and d.conflicts == ()


# --- B1 (reviewer): tokens are a multiset; a duplicated model value cannot reuse one source token ---

def test_duplicated_model_value_cannot_reuse_a_single_source_token():
    # Probe A: source 30/70, model [30,30] (70 silently dropped, total 60%).
    d = _bare([30, 30])
    assert d.outcome == r.LOCAL_KEPT and "close_percent_unbound" in d.conflicts


def test_duplicated_70_is_caught_by_the_gate_itself():
    # Over-100 totals are also rejected downstream by FinancialConsistency before the gate runs, so assert the
    # gate function directly: the gate must not depend on that downstream check.
    local = PARSER.parse("BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 30%\nTP2: 120 70%").data
    local_targets = [(Decimal("110"), 0.0, False), (Decimal("120"), 100.0, False)]
    hydrated = {"targets": [{"price": Decimal("110"), "close_percent": 70.0},
                            {"price": Decimal("120"), "close_percent": 70.0}]}
    assert r._unbound_allocation_conflict(local, local_targets, hydrated) is True


def test_single_token_three_targets_second_30_is_unstated():
    # Probe F: source has one "30%", model [30,30,40]: the second 30 has no token; the remainder rule must not bless it.
    text = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 30%\nTP2: 120\nTP3: 130"
    targets = [{"price": 110, "close_percent": 30}, {"price": 120, "close_percent": 30}, {"price": 130, "close_percent": 40}]
    d = go(text, Spy(_reply(targets=targets)))
    assert d.outcome == r.LOCAL_KEPT and "close_percent_unbound" in d.conflicts


def test_single_token_three_targets_only_final_remainder_is_accepted():
    text = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 30%\nTP2: 120 20%\nTP3: 130"
    ok = [{"price": 110, "close_percent": 30}, {"price": 120, "close_percent": 20}, {"price": 130, "close_percent": 50}]
    d = go(text, Spy(_reply(targets=ok)))
    assert d.outcome == r.AI_PARSED and d.conflicts == ()
    bad = [{"price": 110, "close_percent": 30}, {"price": 120, "close_percent": 20}, {"price": 130, "close_percent": 40}]
    d2 = go(text, Spy(_reply(targets=bad)))
    assert d2.outcome == r.LOCAL_KEPT and "close_percent_unbound" in d2.conflicts


def test_repeated_source_tokens_can_state_repeated_values():
    text = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 50%\nTP2: 120 50%"
    d = _bare([50, 50], text)
    assert d.outcome == r.AI_PARSED and d.conflicts == ()


import pytest as _pt


@_pt.fixture(autouse=True)
def _legacy_local_authority(monkeypatch):
    """These tests pin the legacy local-authority behaviour, now behind HISTORICAL_LOCAL_AUTHORITY (default off)."""
    monkeypatch.setenv("HISTORICAL_LOCAL_AUTHORITY", "1")


def test_unread_number_blocks_the_record_and_the_card_says_so():
    from capitalguard.application.services import historical_ai_first_adapter as a
    rec = {"mode": "AI_FIRST", "unread_numbers": ["0.115"]}
    codes = [c for c, _ in a.blockers(rec)]
    assert "UNREAD" in codes
    assert any("لم تحمله القراءة" in line for line in a.review_reason_lines(rec))
