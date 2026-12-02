"""G6 entry truth rules: a fill needs the candle range to contain the entry price, and only completed candles decide.

Covers LONG and SHORT, both boundary edges (inclusive), the never-touched cases on both sides, and the forming-candle
exclusion (a candle whose close is after the fetch time carries a partial high/low and must not decide).
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService, MarketCandle
from capitalguard.application.services.historical_signal_service import HistoricalSignalService


def _t(h, m=0):
    return datetime(2026, 10, 20, h, m, tzinfo=timezone.utc)


def _candle(t, o, h, l, c):
    return MarketCandle("BTCUSDT", "Futures", t, Decimal(str(o)), Decimal(str(h)), Decimal(str(l)), Decimal(str(c)), Decimal("1"), "g6-truth-test")


def _run(db_session, side, posted, entry, stop, targets, candles, fetched_at=None):
    svc = HistoricalSignalService()
    ev = svc.ingest_evidence(db_session, source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=posted, raw_text="g6-truth")
    sig = svc.create_signal(
        db_session, evidence_id=ev.id, decision_timestamp=posted, analyst_id=1, asset="BTCUSDT", side=side,
        entry=Decimal(str(entry)), stop_loss=Decimal(str(stop)),
        targets=[{"price": str(p), "close_percent": 0} for p in targets],
    )
    events = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=sig.id, replay_end=_t(23, 59), candles=candles, fetched_at=fetched_at)
    return [e.event_type for e in events]


def test_long_entry_inside_range_activates(db_session):
    candles = [_candle(_t(13, 1), 81600, 81650, 81490, 81600)]
    assert _run(db_session, "LONG", _t(13), 81500, 81000, [82000], candles) == ["ACTIVATED"]


def test_long_entry_below_range_never_fills(db_session):
    candles = [_candle(_t(13, 1), 81600, 81650, 81490, 81600)]
    assert _run(db_session, "LONG", _t(13), 80000, 79500, [82000], candles) == []


def test_long_entry_above_range_never_fills(db_session):
    candles = [_candle(_t(13, 1), 81600, 81650, 81490, 81600)]
    assert _run(db_session, "LONG", _t(13), 82000, 79500, [83000], candles) == []


def test_short_entry_inside_range_activates(db_session):
    candles = [_candle(_t(13, 1), 81600, 81650, 81490, 81600)]
    assert _run(db_session, "SHORT", _t(13), 81600, 82000, [81000], candles) == ["ACTIVATED"]


def test_short_entry_above_range_never_fills(db_session):
    # The PEPE case: the candle trades entirely below a SHORT sell limit; no fill, no target.
    candles = [_candle(_t(13, 1), 81500, 81550, 81400, 81450)]
    assert _run(db_session, "SHORT", _t(13), 81600, 82000, [81400], candles) == []


def test_short_entry_below_range_never_fills(db_session):
    candles = [_candle(_t(13, 1), 81500, 81550, 81400, 81450)]
    assert _run(db_session, "SHORT", _t(13), 81000, 82000, [80500], candles) == []


def test_long_entry_at_low_edge_fills(db_session):
    candles = [_candle(_t(13, 1), 81600, 81650, 81500, 81600)]
    assert _run(db_session, "LONG", _t(13), 81500, 81000, [82000], candles) == ["ACTIVATED"]


def test_short_entry_at_high_edge_fills(db_session):
    candles = [_candle(_t(13, 1), 81500, 81600, 81400, 81500)]
    assert _run(db_session, "SHORT", _t(13), 81600, 82000, [81000], candles) == ["ACTIVATED"]


def test_forming_candle_decides_nothing(db_session):
    # interval defaults to 1m; the 13:01 candle's close (13:02) is after the fetch time, so it is still forming.
    forming = _candle(_t(13, 1), 81600, 81650, 81490, 81600)
    fetched_at = _t(13, 1) + timedelta(seconds=30)
    assert _run(db_session, "LONG", _t(13), 81500, 81000, [82000], [forming], fetched_at=fetched_at) == []


def test_completed_candle_still_decides(db_session):
    completed = _candle(_t(13, 1), 81600, 81650, 81490, 81600)
    fetched_at = _t(13, 5)
    assert _run(db_session, "LONG", _t(13), 81500, 81000, [82000], [completed], fetched_at=fetched_at) == ["ACTIVATED"]


def test_forming_candle_after_completed_ones_is_ignored(db_session):
    completed = _candle(_t(13, 1), 81600, 81650, 81490, 81600)   # contains the entry
    forming = _candle(_t(13, 5), 99999, 99999, 100, 50000)       # absurd partial range; close 13:06 > fetch 13:05:30
    fetched_at = _t(13, 5) + timedelta(seconds=30)
    types = _run(db_session, "LONG", _t(13), 81550, 81000, [82000], [completed, forming], fetched_at=fetched_at)
    assert types == ["ACTIVATED"], types
