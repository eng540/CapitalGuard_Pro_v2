from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService, MarketCandle
from capitalguard.application.services.single_truth_extraction import parse_reading, verify
from tests.test_g6_annual_macro_replay import _setup

UTC = timezone.utc
D0 = datetime(2025, 1, 1, 12, 30, tzinfo=UTC)


def _series(spike_at, spike_low, close_at, close_price):
    """Minute candles from D0 to Jan 3 00:00. Flat 100 except a wick to spike_low and one close price."""
    out, t = [], D0
    while t < datetime(2025, 1, 3, tzinfo=UTC):
        low, close = Decimal("99"), Decimal("100")
        if t == spike_at:
            low = Decimal(str(spike_low))
        if t == close_at:
            close, low = Decimal(str(close_price)), min(low, Decimal(str(close_price)))
        out.append(MarketCandle(asset="BTCUSDT", market="Futures", open_time=t, open=Decimal("100"), high=Decimal("101"), low=low, close=close, volume=Decimal("1"), data_source="BINANCE_FUTURES"))
        t += timedelta(minutes=1)
    return out


def _run(db_session, series, stop_close):
    signal, bridge = _setup(db_session)
    signal.decision_timestamp = D0; signal.entry = Decimal("100"); signal.stop_loss = Decimal("90")
    signal.targets = [{"price": "130", "close_percent": 100}]
    if stop_close:
        bridge.provenance_json = {**(bridge.provenance_json or {}), "stop_close": stop_close}
    db_session.flush()
    events = HistoricalMarketReplayService().replay_candles(db_session, signal_id=signal.id, candles=series, replay_end=datetime(2025, 1, 3, tzinfo=UTC), interval="1m")
    return [(str(e.event_type), e.price) for e in events if str(e.event_type) != "ACTIVATED"], events


SPIKE = datetime(2025, 1, 2, 8, 40, tzinfo=UTC)
LAST_MIN = datetime(2025, 1, 2, 23, 59, tzinfo=UTC)
FOUR_H_LAST = datetime(2025, 1, 2, 11, 59, tzinfo=UTC)


def test_no_condition_stop_is_an_instant_touch(db_session):
    got, _ = _run(db_session, _series(SPIKE, 89, LAST_MIN, 97), None)
    assert got == [("SL", Decimal("90"))]


def test_1d_condition_ignores_intraday_touch_when_close_is_back_above(db_session):
    got, _ = _run(db_session, _series(SPIKE, 89, LAST_MIN, 97), "1d")
    assert got == []


def test_1d_condition_exits_at_actual_close_when_day_closes_beyond_stop(db_session):
    got, events = _run(db_session, _series(SPIKE, 89, LAST_MIN, 88), "1d")
    assert got == [("SL", Decimal("88"))]
    sl = [e for e in events if str(e.event_type) == "SL"][0]
    assert sl.event_data["candle_rule"] == "CLOSE_CONDITIONED_STOP" and sl.event_data["exit_price_rule"] == "ACTUAL_CLOSE"


@pytest.mark.parametrize("close_price,expected", [(95, []), (89, [("SL", Decimal("89"))])])
def test_4h_condition_uses_the_4h_close(db_session, close_price, expected):
    got, _ = _run(db_session, _series(SPIKE, 89, FOUR_H_LAST, close_price), "4h")
    assert got == expected


def test_target_inside_the_candle_still_counts_before_a_close_stop(db_session):
    series = _series(SPIKE, 89, LAST_MIN, 88)
    series = [MarketCandle(**{**c.__dict__, "high": Decimal("131")}) if c.open_time == datetime(2025, 1, 2, 9, 0, tzinfo=UTC) else c for c in series]
    got, _ = _run(db_session, series, "1d")
    assert got == [("TP1", Decimal("130"))]


def _reply(stop_close):
    return {"message_kind": "SIGNAL", "asset": {"value": "BTC", "evidence": "BTC"}, "side": {"value": "LONG", "source": "STATED", "evidence": "Long"},
            "entry_kind": "SINGLE", "entries": [{"price": "100", "evidence": "Entry 100"}], "stop_loss": {"value": "90", "evidence": "Stop 90"},
            "targets": [{"price": "110", "evidence": "TP 110"}], "market": {"value": None, "evidence": ""}, "leverage": {"value": None, "evidence": ""},
            "stop_close": stop_close}


@pytest.mark.parametrize("value,evidence,text,expected", [
    ("1d", "مشروط بإغلاق 1D", "BTC Long Entry 100 Stop 90 مشروط بإغلاق 1D TP 110", "1d"),
    ("1d", "daily close below", "stop 90 daily close below TP 110", "1d"),
    ("4h", "H4 close above $4", "stop H4 close above $4 TP 110", "4h"),
    ("1d", "Stop 90", "Entry 100 Stop 90 TP 110", None),                  # real words, but no close condition
    ("1d", "4H close below 90", "Stop: 4H close below 90 TP 110", None),    # value and evidence disagree
    ("4h", "daily close below 90", "Stop: daily close below 90 TP 110", None),
    ("1d", "daily close below", "Entry 100 Stop 90 TP 110", None),          # evidence not in the message
    ("4h", "14h close below", "stop 14h close below 90", None),             # 14h is not 4h
    ("1d", "11d close below", "stop 11d close below 90", None),
    ("1d", "إغلاق اليوم", "وقف إغلاق اليوم", None),                         # 'today' is not a daily-close condition
    ("2h", "مشروط بإغلاق: 2H", "وقف مشروط بإغلاق: 2H", "2h"),
    ("5h", "5H close", "stop 5H close", None),                               # does not divide the UTC day
    ("2w", "weekly close", "weekly close stop 90", None),                    # unknown timeframe
])
def test_reader_stop_close_guard(value, evidence, text, expected):
    # Stage 2 (2026-12-22): a frame mismatch is a named conflict, never a
    # silent deletion into a plain touch stop. The stated value is kept and
    # verify blocks with STOP_CLOSE_FRAME_CONFLICT / UNRESOLVED.
    r = parse_reading(_reply({"value": value, "evidence": evidence}))
    failures = verify(text, r)
    codes = {f.code for f in failures}
    if expected is not None:
        assert r.stop_close == expected
        assert not (codes & {"STOP_CLOSE_FRAME_CONFLICT", "STOP_CLOSE_UNRESOLVED"})
    else:
        assert r.stop_close not in (None,)  # kept, not deleted to touch
        assert codes & {"STOP_CLOSE_FRAME_CONFLICT", "STOP_CLOSE_UNRESOLVED"}


def test_reader_without_stop_close_key_is_none():
    r = parse_reading(_reply(None)); verify("BTC Long Entry 100 Stop 90 TP 110", r)
    assert r.stop_close is None


def test_short_side_1d_close_stop(db_session):
    signal, bridge = _setup(db_session)
    signal.decision_timestamp = D0; signal.entry = Decimal("100"); signal.stop_loss = Decimal("110"); signal.side = "SHORT"
    signal.targets = [{"price": "70", "close_percent": 100}]
    bridge.provenance_json = {**(bridge.provenance_json or {}), "stop_close": "1d"}
    db_session.flush()
    def mk(close_price):
        out, t = [], D0
        while t < datetime(2025, 1, 3, tzinfo=UTC):
            high, close = Decimal("101"), Decimal("100")
            if t == SPIKE: high = Decimal("111")
            if t == LAST_MIN: close, high = Decimal(str(close_price)), max(high, Decimal(str(close_price)))
            out.append(MarketCandle(asset="BTCUSDT", market="Futures", open_time=t, open=Decimal("100"), high=high, low=Decimal("99"), close=close, volume=Decimal("1"), data_source="X")); t += timedelta(minutes=1)
        return out
    svc = HistoricalMarketReplayService()
    ev = svc.replay_candles(db_session, signal_id=signal.id, candles=mk(105), replay_end=datetime(2025, 1, 3, tzinfo=UTC), interval="1m")
    assert [str(e.event_type) for e in ev if str(e.event_type) != "ACTIVATED"] == []


def test_short_side_1d_close_stop_exits_at_close(db_session):
    signal, bridge = _setup(db_session)
    signal.decision_timestamp = D0; signal.entry = Decimal("100"); signal.stop_loss = Decimal("110"); signal.side = "SHORT"
    signal.targets = [{"price": "70", "close_percent": 100}]
    bridge.provenance_json = {**(bridge.provenance_json or {}), "stop_close": "1d"}
    db_session.flush()
    out, t = [], D0
    while t < datetime(2025, 1, 3, tzinfo=UTC):
        close = Decimal("112") if t == LAST_MIN else Decimal("100")
        out.append(MarketCandle(asset="BTCUSDT", market="Futures", open_time=t, open=Decimal("100"), high=max(Decimal("101"), close), low=Decimal("99"), close=close, volume=Decimal("1"), data_source="X")); t += timedelta(minutes=1)
    ev = HistoricalMarketReplayService().replay_candles(db_session, signal_id=signal.id, candles=out, replay_end=datetime(2025, 1, 3, tzinfo=UTC), interval="1m")
    assert [(str(e.event_type), e.price) for e in ev if str(e.event_type) != "ACTIVATED"] == [("SL", Decimal("112"))]


def test_missing_closing_minute_means_no_stop_not_a_wrong_exit(db_session):
    series = [c for c in _series(SPIKE, 89, LAST_MIN, 88) if c.open_time != LAST_MIN]
    got, _ = _run(db_session, series, "1d")
    assert got == []


def test_latest_materialization_decides(db_session):
    signal, bridge = _setup(db_session)
    bridge.provenance_json = {**(bridge.provenance_json or {}), "stop_close": "4h"}
    db_session.flush()
    assert HistoricalMarketReplayService()._stop_close_tf(db_session, signal.id, bridge.id) == timedelta(hours=4)
    assert HistoricalMarketReplayService()._stop_close_tf(db_session, signal.id, bridge.id + 999) is None


def _daily(day, low, close):
    return MarketCandle(asset="BTCUSDT", market="Futures", open_time=day, open=Decimal("100"), high=Decimal("101"), low=Decimal(str(low)), close=Decimal(str(close)), volume=Decimal("1"), data_source="BINANCE_FUTURES")


@pytest.mark.parametrize("tf,close,expected", [
    ("4h", 100, ["AMBIGUOUS"]),      # a wick is not a 4h close: cannot be judged from a daily candle
    ("1d", 100, []),                # daily close back above the stop: no exit
    ("1d", 88, ["SL"]),             # daily close beyond the stop: exit (at the daily close)
    (None, 100, ["SL"]),            # no condition stated: plain touch, as before
])
def test_daily_fallback_without_minutes(db_session, tf, close, expected):
    from tests.test_g6_annual_macro_replay import AdaptiveFakeProvider, c
    signal, bridge = _setup(db_session)
    signal.decision_timestamp = D0; signal.entry = Decimal("100"); signal.stop_loss = Decimal("90"); signal.targets = [{"price": "130", "close_percent": 100}]
    if tf:
        bridge.provenance_json = {**(bridge.provenance_json or {}), "stop_close": tf}
    db_session.flush()
    provider = AdaptiveFakeProvider([c(datetime(2025, 1, 1, tzinfo=UTC)), _daily(datetime(2025, 1, 2, tzinfo=UTC), 89, close)], [c(D0)])
    result = HistoricalMarketReplayService().replay_g6(db_session, signal_id=signal.id, materialization_id=bridge.id, start=D0, replay_end=datetime(2025, 1, 4, tzinfo=UTC), provider=provider)
    got = [str(e.event_type) for e in result["events"] if str(e.event_type) not in {"ACTIVATED"}]
    assert got == expected
    if tf == "1d" and close == 88:
        assert [e.price for e in result["events"] if str(e.event_type) == "SL"] == [Decimal("88")]
