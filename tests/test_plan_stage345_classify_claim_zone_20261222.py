"""Plan stages 3-5 acceptance: one historical entry, classification,
claim event+magnitude, zone exceeded target, unified activation contract.

Realistic named prices (owner rule): BTCUSDT 45063.31 and ETHUSDT 1458.16,
Binance BTC/USDT and ETH/USDT via Finnhub, 2026-12-22 17:25:18 / 17:28:07
UTC. All plan levels are within a few percent of those prints, as real
recommendations occur.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

T0 = datetime(2026, 12, 22, 17, 30, tzinfo=timezone.utc)
BTC_REF = D("45063.31")   # Binance BTC/USDT, Finnhub, 2026-12-22 17:25:18 UTC
ETH_REF = D("1458.16")    # Binance ETH/USDT, Finnhub, 2026-12-22 17:28:07 UTC


def candle(minutes, o, h, l, c):
    return SimpleNamespace(open_time=T0 + timedelta(minutes=minutes),
                           open=D(str(o)), high=D(str(h)), low=D(str(l)), close=D(str(c)))


# --- stage 3: one historical entry; staging only when declared ---

def test_staging_captures_only_declared_session(monkeypatch):
    from capitalguard.interfaces.telegram import historical_forwarding_handler as h
    calls = []

    async def fake_staging(update, context, **kw):
        calls.append("staging")

    async def fake_direct(update, context, **kw):
        calls.append("direct")

    monkeypatch.setattr(h, "historical_forward_message_handler", fake_staging)
    monkeypatch.setattr(h, "direct_historical_forward_handler", fake_direct)

    # No session: Direct.
    asyncio.run(h.historical_forward_entry_handler(object(), SimpleNamespace(user_data={})))
    # Stale batch id without explicit declaration: still Direct, never captured.
    asyncio.run(h.historical_forward_entry_handler(
        object(), SimpleNamespace(user_data={h.BATCH_KEY: 7})))
    # Explicitly declared staging session: staging.
    ctx = SimpleNamespace(user_data={})
    h._declare_staging_session(ctx, 7)
    asyncio.run(h.historical_forward_entry_handler(object(), ctx))
    h._clear_staging_session(ctx)
    asyncio.run(h.historical_forward_entry_handler(object(), ctx))
    assert calls == ["direct", "direct", "staging", "direct"]


def test_classification_unified_kinds_and_behaviour():
    from capitalguard.application.services.historical_channel_classification import (
        MESSAGE_KINDS, classify_message)
    assert MESSAGE_KINDS == {"SIGNAL", "ANALYSIS", "UPDATE", "CLOSED_REPORT",
                             "TEST", "SHOWCASE", "TARGET_HIT"}
    total3 = classify_message("TOTAL3 analysis: dominance 8.4%, support 812B, resistance 845B")
    assert total3["message_kind"] == "ANALYSIS" and total3["in_denominator"] is False
    assert total3["simulate"] is False
    hit = classify_message("TP1 hit ✅ +2.4%")
    assert hit["message_kind"] == "TARGET_HIT" and hit["claim_kind"] == "TARGET_HIT"
    assert hit["in_denominator"] is False and hit["simulate"] is False


def _route(data, text="post"):
    from capitalguard.application.services.historical_ai_routing import NO_LOCAL, route_text_ai_first

    async def call(_text):
        return {"status": "success", "data": data}
    return asyncio.run(route_text_ai_first(NO_LOCAL, text, call))


def test_update_closed_targethit_without_plan_never_new_recommendation():
    for kind in ("UPDATE", "CLOSED_REPORT", "TARGET_HIT"):
        d = _route({"asset": "BTCUSDT", "side": "LONG", "entry": None, "stop_loss": None,
                    "targets": [], "message_kind": kind})
        assert d.stage is False and d.outcome == "NON_SIGNAL", kind
        assert d.data["excluded_reason"] == f"MESSAGE_KIND_{kind}_NO_PLAN"


def test_total3_numbered_analysis_outside_denominator_real_trade_passes():
    d = _route({"asset": "TOTAL3USDT", "side": "LONG", "entry": "812000000000",
                "stop_loss": "790000000000", "targets": [{"price": "845000000000"}],
                "message_kind": "SIGNAL"},
               "TOTAL3 dominance analysis, support 812B resistance 845B")
    assert d.stage is False and d.data["aggregate_index"] == "TOTAL3"
    # A real BTC plan near the named live price that mentions TOTAL3 as
    # context is not gated.
    d = _route({"asset": "BTCUSDT", "side": "LONG", "entry": "44900", "stop_loss": "44200",
                "targets": [{"price": "45800", "close_percent": 100}], "message_kind": "SIGNAL"},
               "BTCUSDT LONG Futures entry 44900 stop 44200 target 45800 (TOTAL3 holding support)")
    assert d.stage is True


# --- stage 3: Web Intake through the one correction gate ---

def test_correction_gate_contradictions_and_valid_btc_plan():
    from capitalguard.application.services.correction_blockers import (
        contradiction_blockers, correction_blockers)
    base = {"asset": "BTCUSDT", "side": "LONG", "market": "Futures", "entry": "44900",
            "stop_loss": "44200",
            "targets": [{"price": "45800", "close_percent": 50},
                        {"price": "46600", "close_percent": 50}],
            "channel_info": {"id": 1}, "message_date": T0.isoformat()}
    assert correction_blockers(base) == []
    assert contradiction_blockers({**base, "market": "Spot", "side": "SHORT"})
    assert contradiction_blockers({**base, "market": "Spot", "leverage": "10x"})
    assert contradiction_blockers({**base, "targets": [
        {"price": "45800", "close_percent": 50}, {"price": "45800", "close_percent": 50}]})
    assert contradiction_blockers({**base, "targets": [
        {"price": "45800", "close_percent": 0}, {"price": "46600", "close_percent": 100}]})


# --- stage 4: claim event + magnitude with contributions ---

def test_claim_two_verdicts_and_contributions_btc():
    from capitalguard.application.services.replay_measurement import (
        Levels, claim_comparison, claim_verdict, measure)
    levels = Levels("LONG", D("44900"), D("44200"), (D("45800"), D("46600")),
                    (D("0.5"), D("0.5")), market="Futures")
    events = [
        {"type": "ACTIVATED", "timestamp": T0, "price": "44900"},
        {"type": "TP1", "timestamp": T0 + timedelta(minutes=40), "price": "45800"},
        {"type": "TP2", "timestamp": T0 + timedelta(minutes=95), "price": "46600"},
    ]
    m = measure(levels, events, window_start=T0)
    # 0.5*(900/44900) + 0.5*(1700/44900) = 2.90% approx, contributions sum to it.
    contrib = {c["target"]: D(c["contribution_pct"]) for c in m["contributions"]}
    assert set(contrib) == {"TP1", "TP2"}
    assert abs(sum(contrib.values()) - D(m["pnl_pct"])) <= D("0.02")
    claim = {"final": "PROFIT", "stated_pct": "10.00"}
    cmp_ = claim_comparison(claim, m)
    assert cmp_["event_verdict"] == "AGREE"          # profit did happen
    assert cmp_["magnitude_verdict"] == "DIFFER"     # but not +10%
    assert cmp_["basis"]["market"] == "Futures" and cmp_["basis"]["unit"] == "price_pct"
    assert cmp_["contributions"] == m["contributions"]
    assert claim_verdict(claim, m) == ("DIFFER", "MAGNITUDE_DIFFER")
    # A stated number within declared tolerance agrees on both verdicts.
    near = claim_comparison({"final": "PROFIT", "stated_pct": m["pnl_pct"]}, m)
    assert near["event_verdict"] == near["magnitude_verdict"] == "AGREE"
    # Basis mismatch blocks magnitude only, never invents a contradiction.
    mismatched = claim_comparison(claim, m, basis={"basis_mismatch": "leverage"})
    assert mismatched["magnitude_verdict"] == "UNVERIFIABLE"
    assert mismatched["event_verdict"] == "AGREE"


def test_pre_entry_target_ignored_stop_invalidates_measurement():
    from capitalguard.application.services.replay_measurement import Levels, measure
    levels = Levels("LONG", D("44900"), D("44200"), (D("45800"),), (D("1"),), market="Futures")
    m = measure(levels, [
        {"type": "TP1", "timestamp": T0, "price": "45800"},                    # before entry: ignored
        {"type": "ACTIVATED", "timestamp": T0 + timedelta(minutes=30), "price": "44900"},
        {"type": "TP1", "timestamp": T0 + timedelta(minutes=80), "price": "45800"},
    ])
    assert m["status"] == "CLOSED_TARGETS" and m["pre_entry_target_events"] == ["TP1"]
    dead = measure(levels, [
        {"type": "SL", "timestamp": T0, "price": "44200"},                     # stop before entry
        {"type": "ACTIVATED", "timestamp": T0 + timedelta(minutes=30), "price": "44900"},
    ])
    assert dead["status"] == "INVALIDATED_PRE_ENTRY"
    assert dead["result_contract"]["denominator"] == 0


# --- stage 5: zone exceeded target / valid-target cancellation ---

def test_zone_exceeded_target_excluded_shares_as_written_eth():
    from capitalguard.application.services.entry_zones import zone_edge_order
    # ETH SHORT zone 1470-1500 around the named 1458.16 print. TP1 1465 was
    # already passed at publication (price below it): excluded, no cancel,
    # no profit, its 30% is not redistributed to TP2/TP3.
    candles = [
        candle(0, ETH_REF, "1462", "1450", "1460"),
        candle(5, "1462", "1475", "1460", "1472"),    # fills lower edge 1470
        candle(60, "1472", "1474", "1375", "1385"),   # TP2 1380 reached
        candle(120, "1385", "1400", "1370", "1390"),
    ]
    r = zone_edge_order("SHORT", "1470", "1500", "1540",
                        [{"price": "1465", "close_percent": 30},
                         {"price": "1380", "close_percent": 40},
                         {"price": "1300", "close_percent": 30}],
                        candles, T0, market="Futures")
    assert r["status"] == "OK" and r["state"] != "MISSED"
    assert [e["target"] for e in r["exceeded_targets"]] == ["TP1"]
    assert r["target_shares_pct"] == ["30.00", "40.00", "30.00"] or \
        [D(x) for x in r["target_shares_pct"]] == [D(30), D(40), D(30)]
    assert D(r["residual_pct"]) == D("30.00")  # TP1 share declared, not normalized away
    # Realized is TP2's written 40% only: 0.4*(1470-1380)/|1470-1540| R.
    assert D(r["realized_r"]) == (D("0.4") * D(90) / D(70)).quantize(D("0.0001"))


def test_zone_valid_target_after_publication_cancels_named_btc():
    from capitalguard.application.services.entry_zones import zone_edge_order
    from capitalguard.interfaces.telegram.zones_card import zones_lines
    candles = [
        candle(0, BTC_REF, "45100", "44950", "45080"),
        candle(10, "45080", "45900", "45050", "45850"),  # TP1 45800 before zone fill
    ]
    r = zone_edge_order("LONG", "44200", "44500", "43600",
                        [{"price": "45800", "close_percent": 100}],
                        candles, T0, market="Futures")
    assert r["state"] == "MISSED"
    assert r["cancelled_by"]["target"] == "TP1"
    assert r["cancelled_by"]["market"] == "Futures"
    assert r["cancelled_by"]["time"] == (T0 + timedelta(minutes=10)).isoformat()
    text = "\n".join(zones_lines(r))
    assert "TP1" in text and "Futures" in text


def test_zone_all_targets_passed_named_no_result():
    from capitalguard.application.services.entry_zones import zone_edge_order
    candles = [candle(0, BTC_REF, "45100", "44950", "45080"),
               candle(10, "45080", "45200", "44400", "44500")]
    r = zone_edge_order("LONG", "44200", "44500", "43600",
                        [{"price": "44800", "close_percent": 50},
                         {"price": "44950", "close_percent": 50}],
                        candles, T0, market="Futures")
    assert r["state"] == "ALL_TARGETS_PASSED_AT_PUBLICATION"
    assert r["r_multiple"] is None and len(r["exceeded_targets"]) == 2


def test_zone_partial_shares_never_normalized():
    from capitalguard.application.services.entry_zones import simulate_zones
    candles = [candle(0, BTC_REF, "45100", "44950", "45080"),
               candle(10, "45080", "45120", "44450", "44500"),   # fills zone
               candle(60, "44500", "45900", "44480", "45850"),   # TP1
               candle(120, "45850", "46700", "45700", "46650")]  # TP2
    r = simulate_zones("LONG", "44200", "44500", "43600",
                       [{"price": "45800", "close_percent": 25},
                        {"price": "46600", "close_percent": 25}],
                       candles, T0, market="Futures")
    assert r["shares_status"] == "PARTIAL_DECLARED"
    assert [D(x) for x in r["target_shares_pct"]] == [D(25), D(25)]  # not 50/50
    assert D(r["residual_pct"]) == D("50.00")


# --- stage 5: LIMIT wrong side, live + creation + gap ---

def _alert():
    from capitalguard.application.services.alert_service import AlertService
    s = AlertService.__new__(AlertService)
    s.lifecycle_service = SimpleNamespace(
        activations=[], inval=[],
        process_activation_event=None, process_invalidation_event=None)
    async def activate(item_id, activation_price=None, late=False, **kw):
        s.lifecycle_service.activations.append(item_id)
    async def invalidate(item_id, **kw):
        s.lifecycle_service.inval.append(item_id)
    s.lifecycle_service.process_activation_event = activate
    s.lifecycle_service.process_invalidation_event = invalidate
    s._mark_mutated = lambda t: None
    return s


def _trigger(side, entry, stop, targets):
    from capitalguard.infrastructure.db.models import OrderTypeEnum, RecommendationStatusEnum
    return {"id": 1, "item_type": "recommendation", "status": RecommendationStatusEnum.PENDING,
            "side": side, "order_type": OrderTypeEnum.LIMIT, "entry": D(entry),
            "stop_loss": D(stop), "targets": [{"price": D(t)} for t in targets],
            "processed_events": set()}


def test_live_limit_wrong_side_never_activates_before_touch():
    # LONG LIMIT 45800 above the named BTC print: no activation at market,
    # activation only when price actually reaches 45800.
    s = _alert()
    trig = _trigger("LONG", "45800", "44900", ["46600"])
    asyncio.run(s._evaluate_core_triggers(trig, BTC_REF, BTC_REF, BTC_REF))
    asyncio.run(s._evaluate_core_triggers(trig, D("45500"), D("45500"), D("45500")))
    assert s.lifecycle_service.activations == []
    asyncio.run(s._evaluate_core_triggers(trig, D("45800"), D("45800"), D("45800")))
    assert s.lifecycle_service.activations == [1]
    # SHORT LIMIT 44200 below the print: same, mirrored.
    s = _alert()
    trig = _trigger("SHORT", "44200", "45100", ["43400"])
    asyncio.run(s._evaluate_core_triggers(trig, BTC_REF, BTC_REF, BTC_REF))
    asyncio.run(s._evaluate_core_triggers(trig, D("44500"), D("44500"), D("44500")))
    assert s.lifecycle_service.activations == []
    asyncio.run(s._evaluate_core_triggers(trig, D("44200"), D("44200"), D("44200")))
    assert s.lifecycle_service.activations == [1]
    # A normal limit-side LONG still activates when price comes down to it.
    s = _alert()
    trig = _trigger("LONG", "44500", "43800", ["45800"])
    asyncio.run(s._evaluate_core_triggers(trig, BTC_REF, BTC_REF, BTC_REF))
    asyncio.run(s._evaluate_core_triggers(trig, D("44480"), D("44480"), D("44480")))
    assert s.lifecycle_service.activations == [1]


def test_creation_limit_side_guard_arabic():
    from capitalguard.application.services.creation_service import (
        CreationService, RecommendationValidationError)
    from capitalguard.infrastructure.db.models import OrderTypeEnum
    svc = CreationService.__new__(CreationService)

    class Prices:
        async def get_cached_price(self, asset, market, *a, **kw):
            return BTC_REF
    svc.price_service = Prices()
    with pytest.raises(RecommendationValidationError) as exc:
        asyncio.run(svc._require_valid_stop_entry(
            OrderTypeEnum.LIMIT, "LONG", "BTCUSDT", "Futures", D("45800")))
    assert "LIMIT" in str(exc.value) and "STOP_MARKET" in str(exc.value)
    # Limit-side entries pass.
    asyncio.run(svc._require_valid_stop_entry(
        OrderTypeEnum.LIMIT, "LONG", "BTCUSDT", "Futures", D("44500")))
    asyncio.run(svc._require_valid_stop_entry(
        OrderTypeEnum.LIMIT, "SHORT", "BTCUSDT", "Futures", D("45800")))


def test_gap_open_fill_and_exit_at_open_price():
    from capitalguard.application.services.activation_contract import gap_exit_price
    from capitalguard.application.services.historical_market_replay_service import entry_fill_decision
    # Candle opens below the LONG limit entry: fill at the open, not entry.
    c = candle(5, "44300", "44600", "44250", "44550")
    kind, price = entry_fill_decision("LONG", D("44500"), BTC_REF, c, is_decision_candle=False)
    assert (kind, price) == ("GAP_OPEN", D("44300"))
    # Stop gap: exit at the worse open; target gap: exit at the open.
    assert gap_exit_price("LONG", D("44200"), open_price=D("43900"), is_stop=True) == (D("43900"), "GAP_OPEN")
    assert gap_exit_price("LONG", D("45800"), open_price=D("46100"), is_stop=False) == (D("46100"), "GAP_OPEN")
    assert gap_exit_price("SHORT", D("45400"), open_price=D("45700"), is_stop=True) == (D("45700"), "GAP_OPEN")
