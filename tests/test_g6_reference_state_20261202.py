"""G6 adaptive path: the reference price comes only from the decision candle; it is carried to later days."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService
from tests.test_g6_annual_macro_replay import _setup
from tests.test_g6_lifecycle_contract import Provider, candle, minute_series

UTC = timezone.utc


def _run(db_session, entry, days, minutes, side="LONG"):
    signal, bridge = _setup(db_session)
    signal.decision_timestamp = datetime(2025, 3, 1, 12, 0, 30, tzinfo=UTC)
    signal.side = side
    signal.entry = Decimal(entry)
    signal.stop_loss = Decimal("50") if side == "LONG" else Decimal("150")
    signal.targets = [{"price": "120" if side == "LONG" else "80", "close_percent": 100}]
    return HistoricalMarketReplayService().replay_g6(
        db_session, signal_id=signal.id, materialization_id=bridge.id, start=signal.decision_timestamp,
        replay_end=datetime(2025, 3, 4, tzinfo=UTC), provider=Provider(days, minutes))


def test_day_zero_without_minutes_leaves_reference_unknown(db_session):
    days = [candle(datetime(2025, 3, d, tzinfo=UTC), 101, 99) for d in (1, 2, 3)]
    result = _run(db_session, "100", days, {})
    assert result["run"].result_json["reference_price_status"] == "UNKNOWN"


def test_reference_from_day_zero_is_kept_for_later_days(db_session):
    # Day 0 minutes exist (decision candle open = 100) but never reach the buy limit 95. Day 2 minutes reach it.
    d0 = datetime(2025, 3, 1, tzinfo=UTC)
    d1 = datetime(2025, 3, 2, tzinfo=UTC)
    days = [candle(d0, 101, 99), candle(d1, 101, 94), candle(datetime(2025, 3, 3, tzinfo=UTC), 101, 99)]
    # day 1 gaps entirely below the buy limit 95 (open 94, high 94, low 90): only a kept reference lets it fill (GAP_OPEN).
    def _gap(t):
        from capitalguard.application.services.historical_market_replay_service import MarketCandle
        return MarketCandle(asset="BTCUSDT", market="Futures", open_time=t, open=Decimal("94"), high=Decimal("94"), low=Decimal("90"), close=Decimal("92"), volume=Decimal("1"), data_source="FAKE")
    days[1] = candle(d1, 94, 90)
    minutes = {d0: minute_series(datetime(2025, 3, 1, 12, 0, tzinfo=UTC), d1, 101, 99),
               d1: [_gap(d1 + timedelta(minutes=i)) for i in range(1440)]}
    result = _run(db_session, "95", days, minutes)
    assert result["run"].result_json["reference_price_status"] == "KNOWN"
    assert [e.event_type for e in result["events"]][:1] == ["ACTIVATED"]
    assert result["events"][0].event_data["fill_kind"] == "GAP_OPEN"


def test_daily_fallback_behind_the_stop_is_not_activated(db_session):
    # No minutes anywhere: the daily candle opens below the stop and touches the entry. It must not become ACTIVATED.
    d0 = datetime(2025, 3, 1, tzinfo=UTC)
    days = [candle(d0, 101, 99), candle(datetime(2025, 3, 2, tzinfo=UTC), 96, 40), candle(datetime(2025, 3, 3, tzinfo=UTC), 101, 99)]
    result = _run(db_session, "95", days, {})
    assert "ACTIVATED" not in [e.event_type for e in result["events"]]
