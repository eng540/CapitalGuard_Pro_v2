"""CG-A04 gap exit at open, CG-A05 costs declared beside the number, CG-A13 zone + daily-close stop as written."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from capitalguard.application.services.entry_zones import simulate_zones, zone_edge_order
from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService, MarketCandle
from capitalguard.domain.result_contract import aggregation_contract, measurement_contract
from capitalguard.interfaces.telegram.measurement_card import measurement_card
from capitalguard.interfaces.telegram.zones_card import zones_lines
from tests.test_g6_annual_macro_replay import _setup

UTC = timezone.utc
T0 = datetime(2025, 1, 1, 12, 0, tzinfo=UTC)


def _candle(i, o, h, l, c):
    return MarketCandle(asset="BTCUSDT", market="Futures", open_time=T0 + timedelta(minutes=i),
                        open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)), close=Decimal(str(c)),
                        volume=Decimal("1"), data_source="X")


def _replay(db_session, *, side, entry, stop, target, candles):
    signal, _bridge = _setup(db_session)
    signal.decision_timestamp = T0; signal.side = side
    signal.entry = Decimal(str(entry)); signal.stop_loss = Decimal(str(stop))
    signal.targets = [{"price": str(target), "close_percent": 100}]
    db_session.flush()
    return HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=signal.id, candles=candles,
        replay_end=T0 + timedelta(hours=2), interval="1m")


# --- CG-A04: a gap through the stop exits at the candle open, never at the better stop level ---
def test_gap_stop_long_exits_at_open_not_stop_level(db_session):
    events = _replay(db_session, side="LONG", entry=100, stop=90, target=130,
                     candles=[_candle(0, 100, 101, 99, 100), _candle(1, 80, 82, 79, 81)])
    sl = [e for e in events if str(e.event_type) == "SL"]
    assert len(sl) == 1 and sl[0].price == Decimal("80")
    assert sl[0].event_data["exit_price_rule"] == "GAP_OPEN"
    assert sl[0].event_data["stop_level"] == "90"


def test_gap_stop_short_exits_at_open_not_stop_level(db_session):
    events = _replay(db_session, side="SHORT", entry=100, stop=110, target=70,
                     candles=[_candle(0, 100, 101, 99, 100), _candle(1, 120, 121, 118, 119)])
    sl = [e for e in events if str(e.event_type) == "SL"]
    assert len(sl) == 1 and sl[0].price == Decimal("120")
    assert sl[0].event_data["exit_price_rule"] == "GAP_OPEN"


def test_touch_stop_still_exits_at_level(db_session):
    events = _replay(db_session, side="LONG", entry=100, stop=90, target=130,
                     candles=[_candle(0, 100, 101, 99, 100), _candle(1, 95, 96, 89, 92)])
    sl = [e for e in events if str(e.event_type) == "SL"]
    assert len(sl) == 1 and sl[0].price == Decimal("90")
    assert sl[0].event_data["exit_price_rule"] == "LEVEL"


def test_gap_target_exits_at_open_same_rule(db_session):
    events = _replay(db_session, side="LONG", entry=100, stop=90, target=110,
                     candles=[_candle(0, 100, 101, 99, 100), _candle(1, 115, 116, 114, 115)])
    tp = [e for e in events if str(e.event_type) == "TP1"]
    assert len(tp) == 1 and tp[0].price == Decimal("115")
    assert tp[0].event_data["exit_price_rule"] == "GAP_OPEN"


def test_zones_gap_target_exits_at_open_same_rule():
    def c(i, o, h, l, cl):
        return SimpleNamespace(open_time=T0 + timedelta(minutes=i), open=o, high=h, low=l, close=cl)
    r = simulate_zones("LONG", "95", "100", "90", [{"price": "110", "close_percent": 100}],
                       [c(0, 102, 103, 99, 101), c(1, 115, 116, 114, 115)], T0)
    assert r["state"] == "CLOSED_TARGETS"
    # only upper tranche (100) filled: (115-100)/3 points over R unit |97.5-90|=7.5
    assert Decimal(r["r_multiple"]) == (Decimal(15) / 3 / Decimal("7.5")).quantize(Decimal("0.0001"))


# --- CG-A05: costs are declared, never a silent zero ---
def test_measurement_contract_declares_costs_not_included():
    c = measurement_contract({"status": "CLOSED_TARGETS", "pnl_pct": "4.13", "r_multiple": "0.67",
                              "realized_pct": "100", "residual_pct": "0"})
    assert c["costs_included"] is False
    assert c["costs"]["fees"] == "NOT_INCLUDED"
    assert c["costs"]["funding"] == "NOT_INCLUDED"
    assert c["costs"]["slippage"] == "NOT_INCLUDED"
    assert "قبل الرسوم والتمويل والانزلاق" in c["costs"]["label_ar"]


def test_aggregation_contract_declares_costs_not_included():
    c = aggregation_contract(scope="X", total=1, winning=1, losing=0, breakeven=0,
                             aggregate=Decimal("4.13"), weighted=1, legacy=0, incomplete=0)
    assert c["costs_included"] is False and "قبل الرسوم والتمويل والانزلاق" in c["costs"]["label_ar"]


def test_measurement_card_shows_costs_beside_result():
    m = {"status": "CLOSED_TARGETS", "pnl_pct": "4.13", "r_multiple": "0.67",
         "result_contract": measurement_contract({"status": "CLOSED_TARGETS", "pnl_pct": "4.13",
                                                  "r_multiple": "0.67", "realized_pct": "100", "residual_pct": "0"}),
         "targets": [], "timeline": []}
    card = measurement_card(m)
    assert "+4.13%" in card and "قبل الرسوم والتمويل والانزلاق" in card


# --- CG-A13: zone + daily-close stop simulated and shown as written (ETH shape) ---
def _zone_candles(rows):
    # rows: (minutes_from_T0, o, h, l, c); T0 is midday, daily close boundary is next 00:00 UTC = +720m.
    # Minutes between stated rows are filled flat at the previous close (a contiguous 1m series).
    by_minute = {m: (o, h, l, c) for m, o, h, l, c in rows}
    out, last = [], rows[0][4]
    for m in range(0, max(by_minute) + 1):
        o, h, l, c = by_minute.get(m, (last, last, last, last))
        out.append(SimpleNamespace(open_time=T0 + timedelta(minutes=m), open=o, high=h, low=l, close=c))
        last = c
    return out


def test_zone_daily_close_stop_ignores_intraday_wick_then_target():
    # SHORT zone 2920.72-3083, stop 3100 on daily close: wick above 3100 intraday, day closes below it, target later.
    candles = _zone_candles([
        (0, 2900, 2950, 2890, 2940),      # reference below zone; lower edge 2920.72 fills (touch)
        (1, 3050, 3150, 3040, 3060),      # wick through stop: NOT a daily close
        (719, 3060, 3070, 3050, 3060),    # last minute of the day closes at 3060 < 3100
        (720, 2900, 2910, 2790, 2800),    # target 2800 reached next day
    ])
    r = zone_edge_order("SHORT", "2920.72", "3083", "3100",
                        [{"price": "2800", "close_percent": 100}], candles, T0, stop_close="1d")
    assert r["status"] == "OK" and r["state"] == "CLOSED_TARGETS"
    assert r["zone_low"] == "2920.72" and r["zone_high"] == "3083"
    assert r["stop_close"] == "1d"
    lines = "\n".join(zones_lines(r))
    assert "2920.72" in lines and "3083" in lines and "إغلاق يومي" in lines
    assert "قبل الرسوم والتمويل والانزلاق" in lines


def test_zone_daily_close_stop_exits_at_actual_daily_close():
    candles = _zone_candles([
        (0, 2900, 2950, 2890, 2940),
        (719, 3120, 3130, 3110, 3125),    # day closes at 3125 beyond stop 3100
    ])
    r = zone_edge_order("SHORT", "2920.72", "3083", "3100",
                        [{"price": "2800", "close_percent": 100}], candles, T0, stop_close="1d")
    assert r["state"] == "CLOSED_STOP"
    assert r["stop_exit_price"] == "3125"
    # edge 2920.72, exit 3125: loss 204.28 over risk |2920.72-3100|=179.28
    assert Decimal(r["r_multiple"]) == (Decimal("-204.28") / Decimal("179.28")).quantize(Decimal("0.0001"))


def test_close_conditioned_stop_target_touch_and_gap_prices(db_session):
    # Reviewer blocker 15038: ACTUAL_CLOSE belongs to the close-conditioned STOP only;
    # a target in the same plan exits at its level on touch and at the open on a gap.
    signal, bridge = _setup(db_session)
    signal.decision_timestamp = T0; signal.side = "LONG"
    signal.entry = Decimal("100"); signal.stop_loss = Decimal("90")
    signal.targets = [{"price": "110", "close_percent": 100}]
    bridge.provenance_json = {**(bridge.provenance_json or {}), "stop_close": "1d"}
    db_session.flush()
    events = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=signal.id,
        candles=[_candle(0, 100, 101, 99, 100), _candle(1, 105, 112, 104, 105)],
        replay_end=T0 + timedelta(hours=2), interval="1m")
    tp = [e for e in events if str(e.event_type) == "TP1"]
    assert len(tp) == 1 and tp[0].price == Decimal("110")
    assert tp[0].event_data["exit_price_rule"] == "LEVEL"
    assert HistoricalMarketReplayService._gap_exit("LONG", Decimal("115"), Decimal("110"), is_stop=False) == (Decimal("115"), "GAP_OPEN")


def test_zone_daily_close_cancel_before_entry_is_not_a_gap():
    # Reviewer 15042: a close-conditioned cancel before fill keeps its close price/time
    # separate from any opening gap, and the card says so.
    # reference unknown (series starts late): fill needs containment, and no candle contains the edge
    candles = _zone_candles([
        (10, 2900, 2910, 2890, 2900),
        (719, 3120, 3130, 3110, 3125),    # day closes beyond stop 3100
    ])[10:]
    r = zone_edge_order("SHORT", "2920.72", "3083", "3100",
                        [{"price": "2800", "close_percent": 100}], candles, T0, stop_close="1d")
    assert r["close_stop_cancel"]["price"] == "3125"
    assert r["close_stop_cancel"]["time"] == "2025-01-02T00:00:00+00:00"  # daily boundary, not 23:59 open
    assert r["gap_through_stop_no_entry"] is False and r["gap_open_price"] is None
    assert r["zones"][0]["cancel_reason"] == "CLOSE_STOP"
    lines = "\n".join(zones_lines(r))
    assert "تحقق شرط إغلاق الوقف" in lines and "ليست فجوة افتتاح" in lines
