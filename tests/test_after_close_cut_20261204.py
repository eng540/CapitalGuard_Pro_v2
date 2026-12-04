"""P0-2 (owner directive 57282759-90): after a terminal event (SL or the last target) no later event may be recorded.
The daily-fallback branch (no minute evidence) used to `continue` past the terminal check."""
from datetime import datetime, timezone
from decimal import Decimal

from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService
from capitalguard.application.services.historical_market_replay_service import MarketCandle
from tests.test_g6_annual_macro_replay import AdaptiveFakeProvider, _setup, c

UTC = timezone.utc


def _run(db_session, daily):
    signal, bridge = _setup(db_session)
    signal.decision_timestamp = datetime(2025, 1, 1, 12, 30, tzinfo=UTC)
    signal.side = "LONG"; signal.entry = Decimal("100"); signal.stop_loss = Decimal("90"); signal.targets = [{"price": "110", "close_percent": 100}]
    # Day 0 has minute evidence above the entry (the position is pending); later days have none: daily fallback branch.
    day0 = MarketCandle(asset="BTCUSDT", market="Futures", open_time=datetime(2025, 1, 1, 12, 31, tzinfo=UTC), open=Decimal("105"),
                        high=Decimal("106"), low=Decimal("104"), close=Decimal("105"), volume=Decimal("1"), data_source="BINANCE_FUTURES")
    provider = AdaptiveFakeProvider(daily, [day0])
    return HistoricalMarketReplayService().replay_g6(db_session, signal_id=signal.id, materialization_id=bridge.id,
                                                      start=signal.decision_timestamp, replay_end=datetime(2025, 1, 20, tzinfo=UTC), provider=provider)


def test_no_target_event_after_the_stop_in_daily_fallback(db_session):
    daily = [c(datetime(2025, 1, 1, tzinfo=UTC), high=106, low=104), c(datetime(2025, 1, 2, tzinfo=UTC)), c(datetime(2025, 1, 3, tzinfo=UTC), high=100, low=89), c(datetime(2025, 1, 4, tzinfo=UTC), high=111)]
    types = [e.event_type for e in _run(db_session, daily)["events"]]
    assert types == ["ACTIVATED", "SL"], types


def test_no_stop_event_after_the_last_target_in_daily_fallback(db_session):
    daily = [c(datetime(2025, 1, 1, tzinfo=UTC), high=106, low=104), c(datetime(2025, 1, 2, tzinfo=UTC)), c(datetime(2025, 1, 3, tzinfo=UTC), high=111, low=101), c(datetime(2025, 1, 4, tzinfo=UTC), high=100, low=80)]
    types = [e.event_type for e in _run(db_session, daily)["events"]]
    assert types == ["ACTIVATED", "TP1"], types


def test_measure_ignores_events_after_the_stop_and_after_the_last_target():
    from datetime import timedelta
    from capitalguard.application.services.replay_measurement import Levels, measure
    t0 = datetime(2026, 9, 15, 11, 0, tzinfo=UTC)
    ev = lambda k, m, p: {"type": k, "timestamp": t0 + timedelta(minutes=m), "price": p}
    lv = Levels("LONG", Decimal(100), Decimal(90), (Decimal(110), Decimal(120)), (Decimal("0.5"), Decimal("0.5")))
    m = measure(lv, [ev("ACTIVATED", 0, "100"), ev("SL", 10, "90"), ev("TP1", 20, "110"), ev("TP2", 30, "120")])
    assert m["status"] == "CLOSED_STOP" and m["pnl_pct"] == "-10.00" and m["after_close_events"] == ["TP1", "TP2"]
    assert [x["event"] for x in m["timeline"]] == ["ENTRY", "SL"]
    m2 = measure(lv, [ev("ACTIVATED", 0, "100"), ev("TP1", 10, "110"), ev("TP2", 20, "120"), ev("SL", 30, "90")])
    assert m2["status"] == "CLOSED_TARGETS" and m2["pnl_pct"] == "15.00" and m2["after_close_events"] == ["SL"]
