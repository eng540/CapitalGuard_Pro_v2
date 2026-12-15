from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

from capitalguard.application.services.entry_zone_overlay import compare_entry_scenarios
from capitalguard.application.services.historical_market_replay_service import MarketCandle
from capitalguard.interfaces.telegram.zones_card import zones_lines

T0 = datetime(2025, 1, 1, tzinfo=timezone.utc)


def candle(minute, o, hi, lo, close, market="SPOT"):
    return MarketCandle("TESTUSDT", market, T0 + timedelta(minutes=minute), D(o), D(hi), D(lo), D(close), D(1), "FIXTURE")


def args():
    return dict(side="LONG", entry="110", entry_high="100", stop_loss="90", targets=[{"price": "120", "close_percent": 100}],
                candles=[candle(0, 115, 116, 113, 115), candle(1, 115, 116, 109, 111), candle(2, 110, 111, 104, 105),
                         candle(3, 106, 108, 99, 103), candle(4, 103, 122, 102, 121)],
                decision_time=T0, evidence_end=T0 + timedelta(minutes=5), interval="1m", market="SPOT", asset="TESTUSDT", coverage="FULL")


def test_existing_counterfactual_scenarios_share_bounded_evidence_and_show_explicit_r_basis():
    result = compare_entry_scenarios(**args())
    assert result["status"] == "OK"
    assert [(r["case"], r["price"]) for r in result["scenarios"]] == [("FIRST", "110"), ("MIDDLE", "105"), ("LAST", "100")]
    assert result["r_range"] == {"low": "0.6667", "high": "1.3333", "basis": "COMMON_MIDPOINT_RISK"}
    lines = zones_lines({"mode": "EDGE_ORDER", "status": "OK", "edge": "110", "scenario_comparison": result})
    assert any("المنطقة أمر واحد" in line for line in lines)
    assert any("R بمخاطرة المنتصف المشتركة" in line for line in lines)


def test_gaps_wrong_market_open_bar_and_same_candle_order_do_not_make_range():
    kw = args()
    bars = kw["candles"]
    for v in [dict(candles=bars[:2]+bars[3:]), dict(candles=bars[:-1]+[candle(4, 103, 122, 102, 121, "FUTURES")]),
              dict(evidence_end=T0 + timedelta(minutes=4, seconds=59)),
              dict(candles=bars[:-1]+[candle(4, 103, 122, 89, 121)]), dict(coverage="PARTIAL_WINDOW"), dict(stop_close=True)]:
        assert compare_entry_scenarios(**{**kw, **v})["r_range"] is None


def test_signed_r_and_utc_timestamp_are_isolated_in_arabic_card():
    result = compare_entry_scenarios(**args())
    result["scenarios"][0]["r_multiple"] = "-0.6667"
    result["r_range"]["low"] = "-0.6667"
    card = "\n".join(zones_lines({"mode": "EDGE_ORDER", "status": "OK", "edge": "110", "scenario_comparison": result}))
    assert "\u2066-0.67R\u2069" in card and "\u2066+1.33R\u2069" in card
    assert "\u20662025-01-01 00:05 UTC\u2069" in card
