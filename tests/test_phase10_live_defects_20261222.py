"""Phase-10 live acceptance defects (owner plan approved 2026-12-22).

Sample prices are the real forwarded sample's own prices (Premium Club /
Crypto - BTC- ADNAN, Dec 2025/2026 posts), never invented far prices.
"""
import asyncio
from decimal import Decimal

from capitalguard.application.services.historical_structured_review import (
    _target_share_evidence, source_review,
)
from capitalguard.application.services.replay_measurement import (
    Levels, claim_comparison, claim_from_stated, measure,
)

PREMIUM_BTC_LONG = (
    "Btc Long \n\nLev - 10-20x (As per your Risk Management)\n\n"
    "💠 Entry 1 -\u00a0 46.8k CMP (50%) \n\n💠 Entry 2 -\u00a0 45.4k (50%) \n\n"
    "🎯 Targets\u00a0 - 48.2k - 49.8k - 52k - 55k (25% Each)\n\n"
    "⛔️ Stoploss - H1 close below $43.6k\n\n@CryptoSignals"
)
XRP = (
    "🔴 #XRPUSDT • SHORT\n🏁 TRADE CLOSED\nResult: +6.03%\nExit: 1.900\n"
    "🚪 Entry: 2.175\n🛑 Stop : 2.260 (Risk: -3.91%)\n🎯 **TARGETS**\n"
    "✅ TP1: ~~2.150~~ (20%)\n✅ TP2: ~~2.100~~ (30%)\n"
    "✅ TP3: ~~2.050~~ (30%)\n✅ TP4: ~~1.900~~ (20%)"
)
DOGE = (
    "🔴 #DOGEUSDT • SHORT\nResult: +6.23%\n🚪 Entry: 0.14820\n🛑 Stop : 0.15500 (Risk: -4.59%)\n"
    "🎯 **TARGETS**\n✅ TP1: ~~0.14700~~ (20%)\n✅ TP2: ~~0.14500~~ (20%)\n"
    "✅ TP3: ~~0.14200~~ (20%)\n✅ TP4: ~~0.13500~~ (20%)\n✅ TP5: ~~0.13000~~ (20%)"
)
BTC_90000 = (
    "🔴 #BTCUSDT • SHORT\nResult: +0.04%\nExit: 93,000.00\n🚪 Entry: 90,000.00\n"
    "🛑 Stop : 93,000.00 (Risk: -3.33%)\n🎯 **TARGETS**\n"
    "✅ TP1: ~~89,800.00~~ (20%)\n🎯 TP2: 88,000.00 (10%)\n"
    "⏳ TP3: 87,000.00 (20%)\n⏳ TP4: 77,000.00 (50%)"
)
LSK = (
    "🟢 #LSKUSDT • LONG\nResult: +0.95%\nExit: 0.19500\n🚪 Entry: 0.21000\n"
    "🛑 Stop : 0.19500 (Risk: -7.14%)\n🎯 **TARGETS**\n"
    "✅ TP1: ~~0.22000~~ (20%)\n🎯 TP2: 0.24000 (20%)\n⏳ TP3: 0.25000 (20%)\n"
    "⏳ TP4: 0.26000 (20%)\n⏳ TP5: 0.28300 (20%)"
)
GAIN_PCT = (
    "📈 #2ZUSDT • 0.12925\n🟢 LONG • 20x\n🏁 TRADE CLOSED\nNet Result: 0.00%\n"
    "🚪 Entry : 0.13250\n🛑 Stop : 0.12950 (2.26% Risk)\n🎯 **TARGETS**\n"
    "🚀 TP1: **0.15000** (13.2%)\n⏳ TP2: 0.20000 (50.9%)\n⏳ TP3: 0.30000 (126.4%) 📦100%"
)


def _reading(entry, prices, shares):
    return {"entry": entry, "targets": [
        {"price": p, "close_percent": s, "pct_observed": s is not None}
        for p, s in zip(prices, shares)]}


# --- أ: correct written shares bind, never "conflicting" ---
def test_written_shares_bind_for_sample_formats():
    cases = [
        (PREMIUM_BTC_LONG, 46800, [48200, 49800, 52000, 55000], [25] * 4),
        (XRP, 2.175, [2.15, 2.10, 2.05, 1.90], [20, 30, 30, 20]),
        (DOGE, 0.1482, [0.147, 0.145, 0.142, 0.135, 0.13], [20] * 5),
        (BTC_90000, 90000, [89800, 88000, 87000, 77000], [20, 10, 20, 50]),
        (LSK, 0.21, [0.22, 0.24, 0.25, 0.26, 0.283], [20] * 5),
    ]
    for text, entry, prices, shares in cases:
        info = _target_share_evidence(text, _reading(entry, prices, shares))
        assert [str(b) for b in info["bound"]] == [str(s) for s in shares], text[:40]
        assert info["conflicting"] is False


def test_gain_percent_is_not_a_share():
    info = _target_share_evidence(GAIN_PCT, _reading(0.1325, [0.15, 0.2, 0.3], [None] * 3))
    assert info["bound"][0] is None and info["bound"][1] is None
    assert str(info["bound"][2]) == "100"  # 📦-marked share still binds
    assert info["conflicting"] is False


def test_source_review_shares_complete_and_measured():
    rec = {"final_reading": {"asset": "XRPUSDT", "side": "SHORT", "entry": 2.175,
                             "stop_loss": 2.26, "market": "FUTURES",
                             "targets": _reading(2.175, [2.15, 2.10, 2.05, 1.90],
                                                 [20, 30, 30, 20])["targets"]}}
    review = source_review(rec, XRP)
    assert review["data_contract"]["shares"]["status"] == "COMPLETE"
    assert ("SHARES_NOT_CARRIED", "targets") not in review["issues"]
    events = [{"type": "ACTIVATED", "timestamp": "2025-12-03T16:19:00+00:00", "price": "2.175"},
              {"type": "TP1", "timestamp": "2025-12-04T00:00:00+00:00", "price": "2.15"},
              {"type": "TP2", "timestamp": "2025-12-05T00:00:00+00:00", "price": "2.10"},
              {"type": "TP3", "timestamp": "2025-12-06T00:00:00+00:00", "price": "2.05"},
              {"type": "TP4", "timestamp": "2025-12-15T00:00:00+00:00", "price": "1.90"}]
    m = measure(Levels("SHORT", Decimal("2.175"), Decimal("2.26"),
                       tuple(Decimal(str(p)) for p in (2.15, 2.10, 2.05, 1.90)),
                       tuple(Decimal(s) / 100 for s in (20, 30, 30, 20))), events)
    assert m["pnl_pct"] is not None and Decimal(m["pnl_pct"]) > 0
    assert m["result_contract"]["availability"] == "MEASURED"


def test_legacy_zero_shares_are_absence_not_conflicting():
    from capitalguard.application.services.historical_forwarding_service import (
        HistoricalForwardingService,
    )
    from types import SimpleNamespace
    item = {}
    signal = SimpleNamespace(
        side="SHORT", entry=Decimal("0.1482"), stop_loss=Decimal("0.155"),
        market="FUTURES",
        targets=[{"price": p, "close_percent": 0} for p in (0.147, 0.145, 0.142, 0.135, 0.13)])
    events = [{"type": "ACTIVATED", "timestamp": "2025-12-04T14:57:00+00:00", "price": "0.1482"},
              {"type": "TP1", "timestamp": "2025-12-04T19:13:00+00:00", "price": "0.147"}]
    HistoricalForwardingService._attach_measurement(
        item, signal, events, {"run": None}, "COMPLETED", None)
    m = item["measurement"]
    assert m.get("pnl_note") != "SHARES_INVALID"
    assert m["shares_axis"]["status"] == "UNKNOWN"


def test_reread_when_written_shares_not_carried():
    from capitalguard.application.services.historical_ai_routing import (
        NO_LOCAL, route_text_ai_first_verified,
    )
    calls = []

    async def ai_call(text):
        calls.append(1)
        shares = [None] * 4 if len(calls) == 1 else [20, 30, 30, 20]
        return {"status": "success", "data": {
            "asset": "XRPUSDT", "side": "SHORT", "entry": 2.175, "stop_loss": 2.26,
            "market": "FUTURES",
            "targets": [{"price": p, "close_percent": s}
                        for p, s in zip((2.15, 2.10, 2.05, 1.90), shares)]}}

    decision, unread = asyncio.run(route_text_ai_first_verified(NO_LOCAL, XRP, ai_call))
    assert len(calls) >= 2  # re-asked instead of accepting share-less reading
    assert [t["close_percent"] for t in decision.data["targets"]] == [20.0, 30.0, 30.0, 20.0]
    assert not [u for u in unread if str(u).startswith("carry:")]


# --- ب: the reading's declared shape stands; no template reshaping ---
def test_zone_reading_is_never_reshaped_into_levels_by_entry_template():
    # Contract decision 2026-12-29: entry + entry_high declared ZONE by the
    # AI reading stays a zone even when entry-line template evidence matches
    # both prices; only a reading-declared LADDER/levels shape runs per level.
    rec = {"final_reading": {"asset": "BTCUSDT", "side": "LONG", "entry": 46800,
                             "entry_high": 45400, "entry_kind": "ZONE", "stop_loss": 43600,
                             "stop_close": "1h", "market": "FUTURES",
                             "targets": _reading(46800, [48200, 49800, 52000, 55000],
                                                 [25] * 4)["targets"]}}
    review = source_review(rec, PREMIUM_BTC_LONG)
    assert ("MULTI_ENTRY", "entry") not in review["issues"]
    assert review["entry_levels_all"] == [] and review["entry_levels"] == []
    assert review["data_contract"]["shares"]["status"] == "COMPLETE"


def test_zone_overlay_skips_weighted_ladder():
    from capitalguard.application.services.entry_zone_overlay import entry_high_from_metadata
    meta = {"ai_routing": {"final_reading": {
        "entry": "46800", "stop_loss": "43600", "entry_high": "45400",
        "entry_levels": [{"price": "46800", "weight_pct": "50"},
                         {"price": "45400", "weight_pct": "50"}]}}}
    assert entry_high_from_metadata(meta, Decimal("46800"), Decimal("43600")) is None


def test_json_safe_reading_keeps_entry_levels():
    from capitalguard.interfaces.telegram.historical_forwarding_handler import _json_safe_reading
    out = _json_safe_reading({"asset": "BTCUSDT", "entry": 46800,
                              "entry_levels": [{"price": 46800, "weight_pct": 50},
                                               {"price": 45400, "weight_pct": 50}]})
    assert len(out["entry_levels"]) == 2


# --- ج: named review reason; fallback card ---
def test_review_blocked_reason_is_named():
    from capitalguard.interfaces.telegram.presentation_adapter import _partial_reason_line
    line = _partial_reason_line({"status": "REVIEW_REQUIRED",
                                 "reason": "AUTO_PROGRESS_BLOCKED:SEMANTIC_REVIEW_REQUIRED"})
    assert "فحص مطابقة" in line


# --- د: zone card clean, dated, equal split labelled scenario ---
def test_zone_card_clean_and_dated():
    from capitalguard.interfaces.telegram.zones_card import zones_lines
    z = {"mode": "EDGE_ORDER", "status": "OK", "state": "ACTIVE",
         "zone_low": "45800", "zone_high": "47200", "edge": "45800",
         "stop_close": "1h", "realized_r": "0.35", "open_fraction": "0.5",
         "split_stated": False, "evidence_to": "2026-12-22T20:11:00+00:00",
         "zones": [{"state": "FILLED", "fill_price": "45800",
                    "fill_time": "2026-12-15T13:21:00+00:00"}],
         "scenario_comparison": {"scenarios": [], "r_range": None}}
    text = "\n".join(zones_lines(z))
    assert "سيناريوهات بديلة" not in text
    assert "المدى غير قابل للتحقق" not in text
    assert "نشطة حتى آخر شمعة متاحة (2026-12-22 20:11 UTC)" in text
    assert "سيناريو افتراضي بتقسيم متساوٍ" in text
    assert "خارج النتيجة الرسمية والمقام" in text


# --- هـ: magnitude claim needs measured magnitude ---
def test_magnitude_claim_without_measurement_never_agrees():
    for stated, stop in (("0.95", "0.195"), ("0.04", "93000"), ("0.00", "0.1899")):
        claim = claim_from_stated(
            {"stated_result_pct": stated, "exit_price": stop}, stop)
        cmp_ = claim_comparison(claim, {"status": "CLOSED_STOP", "pnl_pct": None,
                                        "targets": []})
        assert cmp_["event_verdict"] == "UNVERIFIABLE"
        assert cmp_["magnitude_verdict"] == "UNVERIFIABLE"


def test_magnitude_sign_contradiction_differs():
    claim = claim_from_stated({"stated_result_pct": "0.95", "exit_price": "0.195"}, "0.195")
    cmp_ = claim_comparison(claim, {"status": "CLOSED_STOP", "pnl_pct": "-7.14",
                                    "targets": []})
    assert cmp_["event_verdict"] == "DIFFER"


# --- و: conditional analysis card + routing ---
def test_conditional_analysis_card():
    from capitalguard.interfaces.telegram.historical_forwarding_handler import (
        conditional_analysis_card,
    )
    card = conditional_analysis_card(
        "بدايه كسر جميل ثباته يعطيها فرصه",
        {"asset": "ARK", "condition": None, "summary": "بداية كسر مشروطة بالثبات"})
    assert "تحليل فني مشروط" in card
    assert "غير معرّف" in card
    assert "لا دخول مذكور ولا وقف" in card
    assert "لا تفعيل ولا أداء" in card
    assert "لم يُحفظ كتوصية" in card


def test_image_analysis_routing_named():
    from capitalguard.application.services.historical_ai_routing import route_image

    async def call():
        return {"status": "error", "error_code": "non_trade_analysis",
                "analysis": {"asset": "ARK", "condition": None, "summary": "كسر مشروط"}}

    decision = asyncio.run(route_image(call))
    assert decision.outcome == "NON_SIGNAL"
    assert decision.failure_class == "AI_NON_TRADE_ANALYSIS"
    assert decision.image_result["analysis"]["asset"] == "ARK"


def test_image_analysis_survives_chart_levels_success_outside_lab():
    # Reviewer blocker: a successful chart-levels pass (data=None, levels
    # read) must not swallow the conditional-analysis verdict outside the
    # lab — the review card still shows, nothing is staged/simulated, and
    # lab chart-levels permissions are not widened.
    from capitalguard.application.services.historical_ai_routing import route_image
    from capitalguard.interfaces.telegram.historical_forwarding_handler import (
        conditional_analysis_card,
    )

    async def call():
        return {"status": "success", "data": None,
                "error_code": "non_trade_analysis",
                "chart_levels": {"levels": [{"price": "0.1540"}]},
                "analysis": {"asset": "ARK", "condition": None,
                             "summary": "بداية كسر مشروطة بالثبات"}}

    decision = asyncio.run(route_image(call, chart_levels_allowed=False))
    assert decision.outcome == "NON_SIGNAL"
    assert decision.failure_class == "AI_NON_TRADE_ANALYSIS"
    assert decision.stage is False
    assert decision.image_result["analysis"]["asset"] == "ARK"
    card = conditional_analysis_card(
        "بدايه كسر جميل ثباته يعطيها فرصه", decision.image_result["analysis"])
    assert "تحليل فني مشروط" in card
    assert "لا تفعيل ولا أداء" in card
    assert "لم يُحفظ كتوصية" in card


# --- ز: timeline card Arabic; batch source time ---
def test_timeline_event_card_is_arabic():
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    card = build_single_result_card(
        {"asset": "BTCUSDT", "side": "SHORT", "entry": "90000", "stop_loss": "93000",
         "market": "FUTURES",
         "targets": [{"price": "89800", "close_percent": 20, "pct_observed": True},
                     {"price": "88000", "close_percent": 10, "pct_observed": True},
                     {"price": "87000", "close_percent": 20, "pct_observed": True},
                     {"price": "77000", "close_percent": 50, "pct_observed": True}]},
        temporal_route="TIMELINE_EVENT",
        source_timestamp="2025-12-08T16:56:48+00:00", source_title="Crypto - BTC- ADNAN")
    assert "بيع" in card.text and "العقود الآجلة" in card.text
    assert "الهدف 1" in card.text and "(20%)" in card.text.replace("\u2066", "").replace("\u2069", "")
    assert "الاتجاه: `SHORT`" not in card.text
    assert "وقت النشر: —" not in card.text
    assert "توقيت عدن" in card.text


# --- ح: duplicate reprocess with lineage, outside denominator ---
def test_duplicate_reprocess_plan():
    from capitalguard.application.services.historical_forwarding_service import (
        duplicate_reprocess_plan,
    )
    canonical = [{"price": p, "close_percent": 0} for p in (0.147, 0.145, 0.142, 0.135, 0.13)]
    fresh = {"targets": [{"price": p, "close_percent": 20, "pct_observed": True}
                         for p in (0.147, 0.145, 0.142, 0.135, 0.13)]}
    plan = duplicate_reprocess_plan(canonical, fresh)
    assert plan is not None
    assert [t["close_percent"] for t in plan["targets"]] == [20.0] * 5
    assert plan["lineage"]["denominator"] == 0
    # already-complete stored shares: plain reuse, no reprocess
    good = [{"price": p, "close_percent": 20, "pct_observed": True}
            for p in (0.147, 0.145, 0.142, 0.135, 0.13)]
    assert duplicate_reprocess_plan(good, fresh) is None
    # fresh reading without observed shares: never filled locally
    unobserved = {"targets": [{"price": p, "close_percent": 20}
                              for p in (0.147, 0.145, 0.142, 0.135, 0.13)]}
    assert duplicate_reprocess_plan(canonical, unobserved) is None


def test_shares_not_carried_reask_names_missing_fields():
    # Live re-acceptance 2026-12-23: the AI kept returning plain target
    # prices for XRP/DOGE/BTC-90000/Premium rows that state shares. The
    # re-ask must name the missing fields (values still read by the AI).
    from capitalguard.application.services import historical_ai_routing as r

    text = ("#XRPUSDT SHORT Entry: 2.175 Stop: 2.260\n"
            "TP1: ~~2.150~~ (20%)\nTP2: ~~2.100~~ (30%)\n"
            "TP3: ~~2.050~~ (30%)\nTP4: ~~1.900~~ (20%)")
    plain = {"status": "success", "data": {
        "asset": "XRPUSDT", "side": "SHORT", "entry": 2.175,
        "stop_loss": 2.26, "market": "FUTURES",
        "targets": [{"price": p} for p in (2.15, 2.1, 2.05, 1.9)]}}
    carried = {"status": "success", "data": {
        "asset": "XRPUSDT", "side": "SHORT", "entry": 2.175,
        "stop_loss": 2.26, "market": "FUTURES",
        "targets": [{"price": p, "close_percent": c} for p, c in
                    ((2.15, 20), (2.1, 30), (2.05, 30), (1.9, 20))]}}
    seen = []

    async def call(t):
        seen.append(t)
        return plain if len(seen) == 1 else carried

    decision, unread = asyncio.run(
        r.route_text_ai_first_verified(r.NO_LOCAL, text, call))
    assert len(seen) == 2
    assert "Reader note" in seen[1] and "close_percent" in seen[1]
    assert [t["close_percent"] for t in decision.data["targets"]] == [20, 30, 30, 20]


# --- ز: price-move percents are not close shares (reviewer blocker 15338) ---
MOVE_PCT_SUM_100 = (
    "#BTCUSDT LONG\nEntry: 100\nStop: 90\n"
    "TP1: 110 (10%)\nTP2: 130 (30%)\nTP3: 160 (60%)")


def test_price_move_percents_summing_100_are_not_adopted_as_shares():
    # Through the reading path: even if the reader returns the move percents
    # as close_percent, the contract must not mark them observed/stated, and
    # official measurement stays blocked (UNKNOWN, denominator-ineligible).
    from capitalguard.application.services import historical_ai_routing as r

    async def call(t):
        return {"status": "success", "data": {
            "asset": "BTCUSDT", "side": "LONG", "entry": 100,
            "stop_loss": 90, "market": "FUTURES",
            "targets": [{"price": p, "close_percent": c} for p, c in
                        ((110, 10), (130, 30), (160, 60))]}}

    decision, _unread = asyncio.run(
        r.route_text_ai_first_verified(r.NO_LOCAL, MOVE_PCT_SUM_100, call))
    targets = decision.data["targets"]
    assert [t["pct_observed"] for t in targets] == [False, False, False]
    review = source_review({"final_reading": decision.data}, MOVE_PCT_SUM_100)
    shares = review["data_contract"]["shares"]
    assert shares["status"] == "UNKNOWN"
    assert shares["money_blocked"] is True
    assert shares["denominator_eligible"] is False
    assert all(t["share_pct"] is None for t in shares["targets"])


def test_written_exit_shares_survive_struck_through_target_prices():
    # The converse: written close shares on struck-through rows stay stated
    # through the reading path and the contract (XRP sample form).
    from capitalguard.application.services import historical_ai_routing as r

    async def call(t):
        return {"status": "success", "data": {
            "asset": "XRPUSDT", "side": "SHORT", "entry": 2.175,
            "stop_loss": 2.26, "market": "FUTURES",
            "targets": [{"price": p, "close_percent": c} for p, c in
                        ((2.15, 20), (2.1, 30), (2.05, 30), (1.9, 20))]}}

    decision, _unread = asyncio.run(
        r.route_text_ai_first_verified(r.NO_LOCAL, XRP, call))
    targets = decision.data["targets"]
    assert [t["close_percent"] for t in targets] == [20.0, 30.0, 30.0, 20.0]
    assert [t["pct_observed"] for t in targets] == [True, True, True, True]
    review = source_review({"final_reading": decision.data}, XRP)
    shares = review["data_contract"]["shares"]
    assert shares["status"] == "COMPLETE"
    assert shares["money_blocked"] is False
    assert [t["share_pct"] for t in shares["targets"]] == ["20", "30", "30", "20"]


def test_prompt_and_reask_distinguish_move_from_close_share():
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))
    from services import llm_parser as L
    prompt = L.SYSTEM_PROMPT_TEXT
    assert "price-move" in prompt and "NOT a close share" in prompt
    assert "sum to 100" in prompt
    assert "struck through" in prompt
    # Re-ask note carries the same distinction (captured through the route).
    from capitalguard.application.services import historical_ai_routing as r
    plain = {"status": "success", "data": {
        "asset": "XRPUSDT", "side": "SHORT", "entry": 2.175,
        "stop_loss": 2.26, "market": "FUTURES",
        "targets": [{"price": p} for p in (2.15, 2.1, 2.05, 1.9)]}}
    carried = {"status": "success", "data": {
        "asset": "XRPUSDT", "side": "SHORT", "entry": 2.175,
        "stop_loss": 2.26, "market": "FUTURES",
        "targets": [{"price": p, "close_percent": c} for p, c in
                    ((2.15, 20), (2.1, 30), (2.05, 30), (1.9, 20))]}}
    seen = []

    async def call(t):
        seen.append(t)
        return plain if len(seen) == 1 else carried

    asyncio.run(r.route_text_ai_first_verified(r.NO_LOCAL, XRP, call))
    assert len(seen) == 2
    assert "price move from entry" in seen[1]
    assert "never return it as close_percent" in seen[1]
    assert "leave a share" in seen[1] and "unknown (null)" in seen[1]


def test_box_marked_decimal_shares_equal_to_move_stay_complete():
    # Reviewer blocker 15342: 📦10.0% is the same written share as 10; the
    # marker binds numerically to its own target line, so shares that equal
    # the price move stay stated/COMPLETE (unmarked moves stay UNKNOWN,
    # covered above).
    from capitalguard.application.services import historical_ai_routing as r
    text = ("#BTCUSDT LONG\nEntry: 100\nStop: 90\n"
            "TP1: 110 📦10.0%\nTP2: 130 📦30.0%\nTP3: 160 📦60.0%")

    async def call(t):
        return {"status": "success", "data": {
            "asset": "BTCUSDT", "side": "LONG", "entry": 100,
            "stop_loss": 90, "market": "FUTURES",
            "targets": [{"price": p, "close_percent": c} for p, c in
                        ((110, 10), (130, 30), (160, 60))]}}

    decision, _unread = asyncio.run(
        r.route_text_ai_first_verified(r.NO_LOCAL, text, call))
    assert [t["pct_observed"] for t in decision.data["targets"]] == [True] * 3
    review = source_review({"final_reading": decision.data}, text)
    shares = review["data_contract"]["shares"]
    assert shares["status"] == "COMPLETE"
    assert shares["money_blocked"] is False
    assert [t["share_pct"] for t in shares["targets"]] == ["10", "30", "60"]


def test_output_contract_targets_are_objects_with_close_percent():
    # Root cause traced live 2026-12-23 (XRP receipt 681, decision_reading
    # close_percent null on every target although the AI was called and the
    # re-ask fired): the share rule asked for close_percent while the
    # Output Format example showed targets as plain numbers, so the model
    # followed the format and the written shares never arrived. The format
    # itself must carry the object shape in text and vision prompts, and
    # the re-ask must name that shape.
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))
    from services import llm_parser as L
    from services import image_parser as I
    assert '"targets": [{"price": 51000, "close_percent": 60}' in L.SYSTEM_PROMPT_TEXT
    assert "ALWAYS objects, never plain numbers" in L.SYSTEM_PROMPT_TEXT
    assert "[51000, 52000]" not in L.SYSTEM_PROMPT_TEXT
    assert '"close_percent": number-or-null' in I.SYSTEM_PROMPT_VISION
    assert "never plain numbers" in I.SYSTEM_PROMPT_VISION
    from capitalguard.application.services import historical_ai_routing as r
    plain = {"status": "success", "data": {
        "asset": "XRPUSDT", "side": "SHORT", "entry": 2.175,
        "stop_loss": 2.26, "market": "FUTURES",
        "targets": [{"price": p} for p in (2.15, 2.1, 2.05, 1.9)]}}
    carried = {"status": "success", "data": {
        "asset": "XRPUSDT", "side": "SHORT", "entry": 2.175,
        "stop_loss": 2.26, "market": "FUTURES",
        "targets": [{"price": p, "close_percent": c} for p, c in
                    ((2.15, 20), (2.1, 30), (2.05, 30), (1.9, 20))]}}
    seen = []

    async def call(t):
        seen.append(t)
        return plain if len(seen) == 1 else carried

    decision, _unread = asyncio.run(
        r.route_text_ai_first_verified(r.NO_LOCAL, XRP, call))
    assert '{"price": number, "close_percent": number-or-null}' in seen[1]
    assert [t["close_percent"] for t in decision.data["targets"]] == [20.0, 30.0, 30.0, 20.0]
    assert [t["pct_observed"] for t in decision.data["targets"]] == [True] * 4


def test_four_affected_cases_carried_shares_complete_and_duplicate_plan():
    # The four live-affected cases: once the AI reading carries the written
    # shares (object shape above), Core marks them observed, the contract is
    # COMPLETE, and the duplicate path reprocesses from the fresh reading
    # with the original stored targets untouched and denominator 0.
    import copy
    from capitalguard.application.services import historical_ai_routing as r
    from capitalguard.application.services.historical_forwarding_service import (
        duplicate_reprocess_plan,
    )
    cases = [
        (XRP, "XRPUSDT", "SHORT", 2.175, 2.26,
         [(2.15, 20), (2.1, 30), (2.05, 30), (1.9, 20)]),
        (DOGE, "DOGEUSDT", "SHORT", 0.1482, 0.155,
         [(0.147, 20), (0.145, 20), (0.142, 20), (0.135, 20), (0.13, 20)]),
        (BTC_90000, "BTCUSDT", "SHORT", 90000, 93000,
         [(89800, 20), (88000, 10), (87000, 20), (77000, 50)]),
        (PREMIUM_BTC_LONG, "BTCUSDT", "LONG", 46800, 43600,
         [(48200, 25), (49800, 25), (52000, 25), (55000, 25)]),
    ]
    for text, asset, side, entry, stop, pairs in cases:
        async def call(t, asset=asset, side=side, entry=entry, stop=stop, pairs=pairs):
            return {"status": "success", "data": {
                "asset": asset, "side": side, "entry": entry,
                "stop_loss": stop, "market": "FUTURES",
                "targets": [{"price": p, "close_percent": c} for p, c in pairs]}}

        decision, _unread = asyncio.run(
            r.route_text_ai_first_verified(r.NO_LOCAL, text, call))
        assert [t["close_percent"] for t in decision.data["targets"]] == [float(c) for _p, c in pairs]
        assert all(t["pct_observed"] for t in decision.data["targets"])
        review = source_review({"final_reading": decision.data}, text)
        shares = review["data_contract"]["shares"]
        assert shares["status"] == "COMPLETE" and shares["money_blocked"] is False
        canonical = [{"price": p, "close_percent": None} for p, _c in pairs]
        snapshot = copy.deepcopy(canonical)
        plan = duplicate_reprocess_plan(canonical, decision.data)
        assert plan is not None
        assert [t["close_percent"] for t in plan["targets"]] == [float(c) for _p, c in pairs]
        assert plan["lineage"]["denominator"] == 0
        assert canonical == snapshot  # original record never mutated
