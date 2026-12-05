"""A stop reached before any fill ends the trade that same day: no later day may fill the order.

Regression for receipts 450/481/478 (#88/#126/#123): a stop-type entry whose day-zero minutes opened
beyond the stop kept surviving as PENDING_ORDER (the invalidation emitted no event and never touched
the lifecycle state), so the next day's macro candle filled it GAP_OPEN and scored targets.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select

from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService, MarketCandle
from capitalguard.application.services.historical_signal_materialization_service import HistoricalSignalMaterializationService
from capitalguard.infrastructure.db.models import HistoricalSignalMaterialization
from capitalguard.domain.coverage import calculate_historical_coverage, interval_delta
from tests.test_historical_signal_materialization_service import accepted_g5_draft

UTC = timezone.utc


class AdaptiveFakeProvider:
    def __init__(self, daily, minutes):
        self.daily = daily; self.minutes = minutes; self.daily_calls = []; self.minute_calls = []; self.client = None
    def fetch_daily(self, **kwargs):
        self.daily_calls.append(kwargs)
        rows = [c for c in self.daily if kwargs["start"] <= c.open_time < kwargs["end"]]
        return rows, "daily-test", calculate_historical_coverage(requested_start=kwargs["start"], requested_end=kwargs["end"], candle_times=(c.open_time for c in rows), interval=interval_delta("1d"))
    def fetch_minute_day(self, **kwargs):
        self.minute_calls.append(kwargs)
        rows = [c for c in self.minutes if kwargs["start"] <= c.open_time < kwargs["end"]]
        return rows, "minute-test", calculate_historical_coverage(requested_start=kwargs["start"], requested_end=kwargs["end"], candle_times=(c.open_time for c in rows), interval=interval_delta("1m"))


def _setup(db_session):
    draft, _ = accepted_g5_draft(db_session)
    signal = HistoricalSignalMaterializationService().materialize(db_session, draft_id=draft.id)
    bridge = db_session.execute(select(HistoricalSignalMaterialization).where(HistoricalSignalMaterialization.signal_id == signal.id)).scalar_one()
    return signal, bridge


def c(t, open_="100", high="101", low="99", close="100"):
    return MarketCandle(asset="BTCUSDT", market="Futures", open_time=t, open=Decimal(open_), high=Decimal(high), low=Decimal(low), close=Decimal(close), volume=Decimal("1"), data_source="BINANCE_FUTURES")


def _flat_minutes(base, count, open_="100", high="100", low="100", close="100"):
    return [c(base + timedelta(minutes=i), open_, high, low, close) for i in range(count)]


def test_stop_before_entry_on_day_zero_is_terminal_and_blocks_later_fill(db_session):
    signal, bridge = _setup(db_session)
    # Stop-type LONG: entry 101 is above the post-time price 100; the price never rises to it and
    # falls straight through the stop 99 at 23:00. The next day opens at 105 (the old GAP_OPEN trap).
    signal.decision_timestamp = datetime(2025, 1, 1, 22, 30, tzinfo=UTC)
    signal.entry = Decimal("101"); signal.stop_loss = Decimal("99"); signal.targets = [{"price": "110", "close_percent": 100}]
    base = datetime(2025, 1, 1, 22, 30, tzinfo=UTC)
    minutes = _flat_minutes(base, 30, "100", "100", "100", "100") + _flat_minutes(base + timedelta(minutes=30), 60, "98.5", "98.6", "98.4", "98.5")
    minutes.append(c(datetime(2025, 1, 2, 0, 0, tzinfo=UTC), "105", "106", "104", "105"))
    daily = [c(datetime(2025, 1, 2, tzinfo=UTC), "105", "106", "104", "105")]
    provider = AdaptiveFakeProvider(daily, minutes)
    result = HistoricalMarketReplayService().replay_g6(db_session, signal_id=signal.id, materialization_id=bridge.id, start=signal.decision_timestamp, replay_end=datetime(2025, 1, 3, tzinfo=UTC), provider=provider)
    assert result["status"] == "COMPLETED"
    assert result["run"].termination_reason == "STOP_BEFORE_ENTRY"
    event_types = [e.event_type for e in result["events"]]
    assert "ACTIVATED" not in event_types and not any(str(t).startswith("TP") for t in event_types)
    assert provider.daily_calls == []  # the trade ended on day zero; no macro window is fetched
    assert len(provider.minute_calls) == 1
    # Coverage is measured from the post-time minutes, not the next-day macro candles (the old run showed
    # FULL because it only counted macro candles from the day after).
    assert float(result["run"].coverage_ratio) >= 0.999
    assert result["run"].provider_metadata["requested_start"] == "2025-01-01T22:30:00+00:00"


def test_stop_type_entry_without_a_stop_touch_still_fills_later(db_session):
    signal, bridge = _setup(db_session)
    # Same stop-type LONG shape, but day zero never touches the stop: the next day may fill.
    signal.decision_timestamp = datetime(2025, 1, 1, 22, 30, tzinfo=UTC)
    signal.entry = Decimal("101"); signal.stop_loss = Decimal("99"); signal.targets = [{"price": "110", "close_percent": 100}]
    base = datetime(2025, 1, 1, 22, 30, tzinfo=UTC)
    minutes = _flat_minutes(base, 90, "100", "100", "100", "100")
    minutes.append(c(datetime(2025, 1, 2, 0, 0, tzinfo=UTC), "102.5", "103", "102", "102.5"))
    daily = [c(datetime(2025, 1, 2, tzinfo=UTC), "102.5", "103", "102", "102.5")]
    provider = AdaptiveFakeProvider(daily, minutes)
    result = HistoricalMarketReplayService().replay_g6(db_session, signal_id=signal.id, materialization_id=bridge.id, start=signal.decision_timestamp, replay_end=datetime(2025, 1, 3, tzinfo=UTC), provider=provider)
    event_types = [e.event_type for e in result["events"]]
    assert "ACTIVATED" in event_types
    assert result["run"].termination_reason != "STOP_BEFORE_ENTRY"
    assert len(provider.daily_calls) == 1 and len(provider.minute_calls) == 2


def test_stop_before_entry_card_line_is_explicit():
    from capitalguard.interfaces.telegram.measurement_card import measurement_card
    text = measurement_card({"status": "STOP_BEFORE_ENTRY"})
    assert "وقف" in text and "لم تُفتح الصفقة" in text


def test_wrong_side_target_fails_loudly_never_simulates(db_session):
    # The #171 sanity rule: a LONG with a target below the entry must fail validation, never count a "hit".
    import pytest
    from capitalguard.application.services.historical_signal_service import HistoricalSignalValidationError
    signal, bridge = _setup(db_session)
    signal.decision_timestamp = datetime(2025, 1, 1, 22, 30, tzinfo=UTC)
    signal.entry = Decimal("100"); signal.stop_loss = Decimal("90"); signal.targets = [{"price": "95", "close_percent": 100}]
    provider = AdaptiveFakeProvider([], [])
    with pytest.raises(HistoricalSignalValidationError):
        HistoricalMarketReplayService().replay_g6(db_session, signal_id=signal.id, materialization_id=bridge.id, start=signal.decision_timestamp, replay_end=datetime(2025, 1, 3, tzinfo=UTC), provider=provider)
    assert provider.daily_calls == [] and provider.minute_calls == []


def test_implausible_entry_fails_loudly_never_simulates(db_session):
    # Waffar TLM #8: an entry ~100x the post-time price (a dropped-zero reading) is never simulated.
    import pytest
    from capitalguard.application.services.historical_signal_service import HistoricalSignalValidationError
    signal, bridge = _setup(db_session)
    signal.decision_timestamp = datetime(2025, 1, 1, 22, 30, tzinfo=UTC)
    signal.entry = Decimal("100"); signal.stop_loss = Decimal("90"); signal.targets = [{"price": "110", "close_percent": 100}]
    base = datetime(2025, 1, 1, 22, 30, tzinfo=UTC)
    minutes = _flat_minutes(base, 30, "1", "1", "1", "1")
    provider = AdaptiveFakeProvider([], minutes)
    with pytest.raises(HistoricalSignalValidationError, match="SANITY_ENTRY_IMPLAUSIBLE"):
        HistoricalMarketReplayService().replay_g6(db_session, signal_id=signal.id, materialization_id=bridge.id, start=signal.decision_timestamp, replay_end=datetime(2025, 1, 3, tzinfo=UTC), provider=provider)
    # and an ordinary 20% limit entry is never tripped by the check
    signal.entry = Decimal("1.2"); signal.stop_loss = Decimal("0.9"); signal.targets = [{"price": "1.3", "close_percent": 100}]
    provider2 = AdaptiveFakeProvider([], _flat_minutes(base, 30, "1", "1", "1", "1"))
    result = HistoricalMarketReplayService().replay_g6(db_session, signal_id=signal.id, materialization_id=bridge.id, start=signal.decision_timestamp, replay_end=datetime(2025, 1, 3, tzinfo=UTC), provider=provider2)
    assert result["status"] in ("COMPLETED", "REPLAY_PARTIAL")
