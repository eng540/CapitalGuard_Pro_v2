"""Stage 2 (2026-12-22): units, stop-close, classification, prompts.

Realistic prices named from the plan: BTCUSDT 45,340.47 Binance Spot
2026-12-22 17:42:50 Aden; levels below sit around that live market.
Local code only labels/blocks: it never adds a level or share absent from
the AI reading (reviewer stage-1 blocker, carried into this stage).
"""
import asyncio
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

from capitalguard.application.services import historical_ai_routing as r
from capitalguard.application.services.entry_zones import simulate_zones, zone_edge_order
from capitalguard.application.services.historical_channel_classification import (
    aggregate_analysis_gate, classify_message)
from capitalguard.application.services.historical_structured_review import source_review
from capitalguard.application.services.signal_text_facts import fix_units
from capitalguard.application.services.single_truth_extraction import Failure, parse_reading, verify
from capitalguard.application.services.stop_close_evidence import (
    normalize_stop_close, stop_close_conflict, stop_close_evidence)

UTC = timezone.utc
Candle = namedtuple("Candle", "open_time open high low close")
LOCAL = SimpleNamespace(parse_status="UNPARSED", data={}, parser_path="x")


def _route(text, data):
    async def call(t):
        return {"status": "success", "data": data}
    return asyncio.run(r.route_text_ai_first(LOCAL, text, call))


def test_explicit_suffix_expands_every_position_and_bare_never_guessed():
    out, notes = fix_units(
        "BTC LONG entry 45.5k-45.9k stop 44.8k TP1 47.5k TP2 49k cap 1.2M",
        {"entry": 45.5, "entry_high": 45.9, "stop_loss": 44.8,
         "entries": [{"price": 45.5}, {"price": 44.9}],
         "targets": [{"price": 47.5}, {"price": 49}]})
    assert out["entry"] == D(45500) and out["entry_high"] == D(45900)
    assert out["stop_loss"] == D(44800)
    assert [t["price"] for t in out["targets"]] == [D(47500), D(49000)]
    # 44.9 has no suffix token in the text: never guessed, never added.
    assert out["entries"][1]["price"] == 44.9
    assert {n["basis"] for n in notes} == {"UNIT_TOKEN"}
    bare, notes = fix_units("entry 45340 targets 47 49",
                            {"entry": 45340, "targets": [{"price": 47}, {"price": 49}]})
    assert [t["price"] for t in bare["targets"]] == [47, 49] and notes == []


def test_routing_real_path_suffix_stop_frame_leverage_raw_claim():
    text = ("BTCUSDT LONG Futures leverage 3/5x\nEntry 45.5k\n"
            "Stop loss 44.8k H4 close below\nTP1 47.5k TP2 49k\nTP1 hit claim")
    decision = _route(text, {
        "asset": "BTCUSDT", "side": "LONG", "market": "FUTURES", "entry": 45.5,
        "stop_loss": 44.8, "stop_close": "H4", "leverage": "3/5x",
        "claim_kind": "TARGET_HIT", "message_kind": "SIGNAL",
        "targets": [{"price": 47.5, "close_percent": 50},
                    {"price": 49, "close_percent": 50}]})
    assert decision.outcome == r.AI_PARSED
    assert decision.data["entry"] == D(45500)
    assert decision.data["stop_loss"] == D(44800)
    assert [t["price"] for t in decision.data["targets"]] == [D(47500), D(49000)]
    assert decision.data["stop_close"] == "4h"
    assert decision.data["leverage"] == "3/5x"  # raw, no end chosen
    assert decision.data["claim_kind"] == "TARGET_HIT"


def test_total3_numbered_analysis_is_not_a_recommendation():
    text = "TOTAL3 analysis: support 800B, resistance 850B, dominance falling, RSI 62"
    decision = _route(text, {
        "asset": "TOTAL3USDT", "side": "LONG", "market": "FUTURES", "entry": 810,
        "stop_loss": 790, "targets": [{"price": 850, "close_percent": 100}]})
    assert decision.outcome == r.NON_SIGNAL
    assert decision.failure_class == "AI_NON_TRADE_ANALYSIS"
    assert decision.data["aggregate_index"] == "TOTAL3"
    assert decision.data["excluded_reason"] == "AGGREGATE_INDEX_ANALYSIS"
    gate = aggregate_analysis_gate(text, {"asset": "TOTAL3"})
    assert gate["in_denominator"] is False
    classified = classify_message(text, {"canonical": {
        "asset": "TOTAL3USDT", "side": "LONG", "entry": 810,
        "stop_loss": 790, "targets": [{"price": 850}]}})
    assert classified["kind"] == "ANALYSIS" and classified["in_denominator"] is False


def test_total3_as_context_does_not_block_a_real_plan():
    text = "TOTAL3 rising. BTCUSDT LONG entry 45500 stop 44800 TP1 47500"
    decision = _route(text, {
        "asset": "BTCUSDT", "side": "LONG", "entry": 45500, "stop_loss": 44800,
        "targets": [{"price": 47500, "close_percent": 100}]})
    assert decision.outcome == r.AI_PARSED and decision.data["asset"] == "BTCUSDT"
    assert aggregate_analysis_gate(text, {"asset": "BTCUSDT"}) is None


def test_two_plans_never_reduced_to_first():
    decision = _route("BTC LONG entry 45500 stop 44800 tp 47500; ETH SHORT entry 1472 stop 1520 tp 1400",
                      {"asset": "BTCUSDT", "side": "LONG", "entry": 45500,
                       "stop_loss": 44800, "signal_count": 2,
                       "targets": [{"price": 47500, "close_percent": 100}]})
    assert decision.outcome == r.NON_SIGNAL
    assert decision.failure_class == "AI_MULTIPLE_SIGNALS"


def test_stop_close_normalizer_all_forms_and_conflict_named():
    for raw, want in [("H1", "1h"), ("H4", "4h"), ("D1", "1d"),
                      ("1h", "1h"), ("4h", "4h"), ("1d", "1d"), ("1D", "1d")]:
        assert normalize_stop_close(raw) == want
    conflict = stop_close_conflict("SL 44800 H4 close below", "1d")
    assert conflict["code"] == "STOP_CLOSE_FRAME_CONFLICT"
    assert conflict["stated_frames"] == ["4h"] and conflict["reading_frame"] == "1d"
    ev = stop_close_evidence("H4", "LONG", "44800")
    assert ev == {"frame": "4h", "direction": "below", "level": "44800",
                  "verified_at": None, "exit_price": None}


def _candles(rows):
    start = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    return [Candle(start + timedelta(hours=i), D(o), D(h), D(l), D(c))
            for i, (o, h, l, c) in enumerate(rows)]


def test_zone_stop_close_h4_touch_does_not_stop_close_does():
    # Zone 45500-45900 around the named live BTC price; stop 44800 on H4 close.
    candles = _candles([
        (45340, 45600, 45300, 45550),   # fills upper edge area
        (45550, 45600, 44700, 45200),   # wick below stop, close above: no stop
        (45200, 45300, 44900, 45100),
        (45100, 45200, 44600, 44750),   # 4h boundary close below stop: exit at close
    ])
    out = zone_edge_order("LONG", 45500, 45900, 44800,
                          [{"price": 47500, "close_percent": 100}],
                          candles, candles[0].open_time, stop_close="H4")
    assert out["status"] == "OK" and out["stop_close"] == "4h"
    assert out["state"] == "CLOSED_STOP"
    assert out["stop_exit_price"] == "44750"
    ev = out["stop_close_evidence"]
    assert ev["frame"] == "4h" and ev["direction"] == "below"
    assert ev["level"] == "44800" and ev["exit_price"] == "44750"
    assert ev["verified_at"] == "2026-12-22T16:00:00+00:00"  # close boundary, not open


def test_zone_unresolved_stop_close_is_declared_not_touch():
    candles = _candles([(45340, 45600, 45300, 45550)])
    out = simulate_zones("LONG", 45500, 45900, 44800,
                         [{"price": 47500, "close_percent": 100}],
                         candles, candles[0].open_time, stop_close="weekly")
    assert out == {"status": "UNUSABLE", "reason": "stop_close_unresolved",
                   "label": out["label"]}


def test_structured_review_suffix_legs_and_frame_conflict():
    text = ("Entry 1 - 45.5k (60%)\nEntry 2 - 44.9k (40%)\n"
            "Stop H4 close below 44.8k\nTP1 47.5k (50%)\nTP2 49k (50%)")
    review = source_review({"final_reading": {
        "side": "LONG", "entry": 45500, "stop_loss": 44800, "stop_close": "1d",
        "targets": [{"price": 47500}, {"price": 49000}]}}, text)
    # Raw suffix legs/shares are evidence only: nothing is filled from raw
    # text. The reading declares no multi-level plan, so no template-generated
    # MULTI_ENTRY appears (contract decision 2026-12-29); the unread leg
    # evidence is named information and the omitted shares still block money.
    assert review["entry_levels_all"] == [] and review["entry_legs"] == []
    assert ("MULTI_ENTRY", "entry") not in review["issues"]
    assert review["entry_evidence_unread"] is True
    assert ("SHARES_NOT_CARRIED", "targets") in review["issues"]
    assert review["target_share_each"] is None
    assert review["explicit_target_shares_matched"] is False
    assert review["stop_close_frames"] == ["4h"]  # 44.8k suffix evidence read
    assert review["stop_close_predicate"]["level"] == "44800"
    assert ("STOP_CLOSE_FRAME_CONFLICT", "stop_close") in review["issues"]
    assert review["stop_close_evidence"]["frame"] == "1d"  # kept, not deleted
    # A frame present only in raw text never fills an absent AI stop_close.
    no_frame = source_review({"final_reading": {
        "side": "LONG", "entry": 45500, "stop_loss": 44800,
        "targets": [{"price": 47500}, {"price": 49000}]}}, text)
    assert no_frame["stop_close_frames"] == ["4h"]
    assert no_frame["stop_close_evidence"] is None


def test_single_truth_unified_kind_raw_leverage_neutral_feedback():
    reply = {"message_kind": "RESULT", "claim_kind": "CLOSED_RESULT", "signal_count": 1,
             "asset": {"value": "BTC", "evidence": "BTC"},
             "side": {"value": "LONG", "source": "STATED", "evidence": "Long"},
             "entry_kind": "SINGLE", "entries": [{"price": "45500", "evidence": "Entry 45.5k"}],
             "stop_loss": {"value": "44800", "evidence": "Stop H4 close below 44.8k"},
             "targets": [{"price": "47500", "evidence": "TP1 47.5k"}],
             "stop_close": {"value": "H4", "evidence": "H4 close below"},
             "market": {"value": None, "evidence": ""},
             "leverage": {"value": "3/5x", "evidence": "Lev 3/5x"}}
    reading = parse_reading(reply)
    assert reading.kind == "CLOSED_REPORT" and reading.claim_kind == "CLOSED_RESULT"
    assert reading.stop_close == "4h"
    assert reading.leverage is None and reading.leverage_raw == "3/5x"
    failures = verify("BTC Long Entry 45.5k Stop H4 close below 44.8k TP1 47.5k Lev 3/5x", reading)
    assert not [f for f in failures if f.code.startswith("STOP_CLOSE")]
    question = Failure("PCT_SUM", "targets", "stated percentages add up to 80, not 100").question()
    assert "80" not in question and "100" not in question  # neutral: no desired value


def test_prompts_carry_guard_claim_raw_leverage_and_caption_not_in_chart():
    import sys
    sys.path.insert(0, "ai_service")
    from services.chart_levels_parser import SYSTEM_PROMPT_CHART_LEVELS
    from services.image_parser import SYSTEM_PROMPT_VISION, _CAPTION, _build_openai_vision_payload
    from services.llm_parser import SYSTEM_PROMPT_TEXT
    from services.single_truth_reader import SYSTEM_PROMPT_SINGLE_TRUTH
    for prompt in (SYSTEM_PROMPT_TEXT, SYSTEM_PROMPT_VISION,
                   SYSTEM_PROMPT_SINGLE_TRUTH, SYSTEM_PROMPT_CHART_LEVELS):
        assert "INJECTION GUARD" in prompt
    for prompt in (SYSTEM_PROMPT_TEXT, SYSTEM_PROMPT_VISION, SYSTEM_PROMPT_SINGLE_TRUTH):
        assert "claim_kind" in prompt and "TOTAL3" in prompt
    assert "3/5x" in SYSTEM_PROMPT_TEXT and "3/5x" in SYSTEM_PROMPT_VISION
    # Caption is part of the signal post, but must not leak into chart read:
    # chart _read_once strips caption text parts from the vision payload.
    _CAPTION.set("BTC LONG entry 45500")
    payload = _build_openai_vision_payload("AAAA", "image/jpeg")
    texts = [c.get("text", "") for m in payload["messages"]
             if isinstance(m.get("content"), list) for c in m["content"] if isinstance(c, dict)]
    assert any("Caption posted with this image" in t for t in texts)
    import inspect
    from services import chart_levels_parser
    assert "Caption posted with this image" in inspect.getsource(chart_levels_parser._read_once)


def test_image_route_aggregate_and_multiple_blocked():
    async def aggregate():
        return {"status": "success", "data": {"asset": "TOTAL3USDT", "side": "LONG",
                                              "entry": 810, "stop_loss": 790,
                                              "targets": [{"price": 850}]}}
    out = asyncio.run(r.route_image(aggregate, retry_delay=0))
    assert out.outcome == r.NON_SIGNAL and out.failure_class == "AI_NON_TRADE_ANALYSIS"

    async def multiple():
        return {"status": "success", "data": {"asset": "BTCUSDT", "side": "LONG",
                                              "entry": 45500, "stop_loss": 44800,
                                              "signal_count": 2,
                                              "targets": [{"price": 47500}]}}
    out = asyncio.run(r.route_image(multiple, retry_delay=0))
    assert out.outcome == r.NON_SIGNAL and out.failure_class == "AI_MULTIPLE_SIGNALS"
