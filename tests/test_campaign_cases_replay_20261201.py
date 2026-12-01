"""Campaign cases 2-4 (BTCUSDT 2026-10-20) replayed from the the message time (Telegram original, or the stated time as fallback) with candles shaped like the day's truth."""
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService, MarketCandle
from capitalguard.application.services.historical_signal_service import HistoricalSignalService


def _t(h, m=0):
    return datetime(2026, 10, 20, h, m, tzinfo=timezone.utc)


def _candle(t, o, h, l, c):
    return MarketCandle("BTCUSDT", "Futures", t, Decimal(str(o)), Decimal(str(h)), Decimal(str(l)), Decimal(str(c)), Decimal("1"), "campaign-test")


def _run(db_session, posted, entry, stop, targets, candles):
    svc = HistoricalSignalService()
    ev = svc.ingest_evidence(db_session, source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=posted, raw_text="campaign")
    sig = svc.create_signal(
        db_session, evidence_id=ev.id, decision_timestamp=posted, analyst_id=1, asset="BTCUSDT", side="LONG",
        entry=Decimal(str(entry)), stop_loss=Decimal(str(stop)),
        targets=[{"price": str(p), "close_percent": 0} for p in targets],
    )
    events = HistoricalMarketReplayService().replay_candles(db_session, signal_id=sig.id, replay_end=_t(23, 59), candles=candles)
    return [e.event_type for e in events]


def _flat(start_h, end_h, price):
    return [_candle(_t(h, m), price, price + 10, price - 10, price) for h in range(start_h, end_h) for m in range(0, 60, 30)]


def test_case2_winner_three_targets(db_session):
    candles = [_candle(_t(13, 1), 81600, 81650, 81490, 81600), _candle(_t(13, 58), 81900, 82010, 81850, 82000),
               _candle(_t(14, 7), 82400, 82510, 82300, 82500), _candle(_t(14, 10), 82900, 83010, 82800, 83000)]
    assert _run(db_session, _t(13), 81500, 81000, [82000, 82500, 83000], candles) == ["ACTIVATED", "TP1", "TP2", "TP3"]


def test_case3_loser_hits_stop(db_session):
    candles = [_candle(_t(17, 1), 82750, 82760, 82690, 82700), _candle(_t(18, 25), 82600, 82610, 82480, 82490)]
    types = _run(db_session, _t(17), 82700, 82500, [83100, 83300], candles)
    assert types[0] == "ACTIVATED" and types == ["ACTIVATED", "SL"], types


@pytest.mark.xfail(strict=True, reason="ENGINE FINDING: LONG activation is candle.high >= entry (SHORT: low <= entry), so a limit entry "
                   "below the market fills on the first candle. Truth: never touched. Needs the side-of-market rule (owner decision).")
def test_case4_never_filled(db_session):
    candles = [_candle(_t(13, 5), 81500, 81600, 81281, 81400), _candle(_t(20, 0), 81500, 81700, 81300, 81600)]
    assert _run(db_session, _t(13), 80000, 79500, [81000, 82000], candles) == []
