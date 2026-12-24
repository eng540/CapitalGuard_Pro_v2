from datetime import datetime, timedelta, timezone
from decimal import Decimal

from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService, MarketCandle
from capitalguard.domain.coverage import calculate_historical_coverage, interval_delta
from tests.test_g6_annual_macro_replay import _setup

UTC = timezone.utc


def candle(t, high=101, low=99):
    # The open sits inside the candle's own range: a real series never opens 100x away from its high/low.
    open_ = (Decimal(str(high)) + Decimal(str(low))) / 2
    return MarketCandle(asset="BTCUSDT", market="Futures", open_time=t, open=open_, high=Decimal(str(high)), low=Decimal(str(low)), close=open_, volume=Decimal("1"), data_source="FAKE")


class Provider:
    def __init__(self, daily, minutes): self.daily, self.minutes = daily, minutes
    def fetch_daily(self, **kwargs):
        rows = [item for item in self.daily if kwargs["start"] <= item.open_time < kwargs["end"]]
        return rows, "daily-test", calculate_historical_coverage(requested_start=kwargs["start"], requested_end=kwargs["end"], candle_times=(item.open_time for item in rows), interval=interval_delta("1d"))
    def fetch_minute_day(self, **kwargs):
        day = kwargs["start"].replace(hour=0, minute=0, second=0, microsecond=0); rows = list(self.minutes.get(day, []))
        return rows, "minute-test", calculate_historical_coverage(requested_start=kwargs["start"], requested_end=kwargs["end"], candle_times=(item.open_time for item in rows), interval=interval_delta("1m"))


def minute_series(start, end, high, low):
    rows=[]; cursor=start.replace(second=0,microsecond=0)
    while cursor < end:
        rows.append(candle(cursor, high, low)); cursor += timedelta(minutes=1)
    return rows


def test_98k_pending_order_has_zero_pnl(db_session):
    signal, bridge = _setup(db_session); signal.decision_timestamp=datetime(2025,11,23,18,54,40,tzinfo=UTC); signal.entry=Decimal("98000"); signal.stop_loss=Decimal("97000"); signal.targets=[{"price":"99000","close_percent":50},{"price":"100000","close_percent":50}]
    days=[candle(datetime(2025,11,23,tzinfo=UTC),90000,88000),candle(datetime(2025,11,24,tzinfo=UTC),89228,87000),candle(datetime(2025,11,25,tzinfo=UTC),90000,88000)]
    day0_start=datetime(2025,11,23,tzinfo=UTC); day0_end=datetime(2025,11,24,tzinfo=UTC)
    minutes={day0_start: minute_series(datetime(2025,11,23,18,54,40,tzinfo=UTC), day0_end, 90000, 88000)}
    result=HistoricalMarketReplayService().replay_g6(db_session,signal_id=signal.id,materialization_id=bridge.id,start=signal.decision_timestamp,replay_end=datetime(2025,11,25,tzinfo=UTC),provider=Provider(days,minutes))
    assert result["status"]=="COMPLETED"; assert result["run"].result_json["lifecycle_status"]=="PENDING_ORDER"; assert result["run"].result_json["pnl_percentage"]=="0"; assert result["events"]==[]; assert result["run"].coverage_status=="FULL"


def test_exact_daily_window_with_one_completed_candle_is_full():
    start = datetime(2025, 11, 24, tzinfo=UTC)
    end = datetime(2025, 11, 25, tzinfo=UTC)
    coverage = calculate_historical_coverage(
        requested_start=start,
        requested_end=end,
        candle_times=[start],
        interval=interval_delta("1d"),
    )
    assert coverage.status.value == "FULL"
    assert coverage.expected_candles == 1
    assert coverage.actual_candles == 1


def test_daily_entry_plus_stop_is_unverifiable(db_session):
    signal, bridge = _setup(db_session); signal.decision_timestamp=datetime(2025,1,1,12,tzinfo=UTC); signal.entry=Decimal("100"); signal.stop_loss=Decimal("90"); signal.targets=[{"price":"110","close_percent":100}]
    days=[candle(datetime(2025,1,1,tzinfo=UTC)),candle(datetime(2025,1,2,tzinfo=UTC),110,90)]
    result=HistoricalMarketReplayService().replay_g6(db_session,signal_id=signal.id,materialization_id=bridge.id,start=signal.decision_timestamp,replay_end=datetime(2025,1,3,tzinfo=UTC),provider=Provider(days,{}))
    assert result["status"]=="COMPLETED_UNVERIFIABLE"; assert result["run"].result_json["lifecycle_status"]=="CLOSED_UNVERIFIABLE"


def test_partial_after_activation_stays_partial(db_session):
    signal, bridge = _setup(db_session); signal.decision_timestamp=datetime(2025,1,1,12,tzinfo=UTC); signal.entry=Decimal("100"); signal.stop_loss=Decimal("90"); signal.targets=[{"price":"110","close_percent":100}]
    days=[candle(datetime(2025,1,1,tzinfo=UTC)),candle(datetime(2025,1,2,tzinfo=UTC)),candle(datetime(2025,1,3,tzinfo=UTC),111,99)]; minutes={datetime(2025,1,1,tzinfo=UTC):[candle(datetime(2025,1,1,12,tzinfo=UTC),101,99)]}
    result=HistoricalMarketReplayService().replay_g6(db_session,signal_id=signal.id,materialization_id=bridge.id,start=signal.decision_timestamp,replay_end=datetime(2025,1,4,tzinfo=UTC),provider=Provider(days,minutes))
    assert result["status"]=="REPLAY_PARTIAL"; assert result["run"].result_json["lifecycle_status"]=="CLOSED_TARGETS"; assert result["run"].termination_reason=="DATA_TRUNCATED_WHILE_ACTIVE"


class PlainProvider:
    """No daily/minute-day surface: forces the generic _replay_g6_checked path."""

    def __init__(self, candles): self.candles = candles
    def fetch(self, **_kwargs): return self.candles, "plain-test"


def test_all_targets_hit_selects_final_target_as_terminal_event(db_session):
    signal, bridge = _setup(db_session); signal.decision_timestamp=datetime(2025,1,1,12,tzinfo=UTC); signal.entry=Decimal("100"); signal.stop_loss=Decimal("90"); signal.targets=[{"price":"110","close_percent":50},{"price":"120","close_percent":50}]
    start = signal.decision_timestamp
    candles = [candle(start,101,99), candle(start+timedelta(minutes=1),111,99), candle(start+timedelta(minutes=2),121,99)]
    result=HistoricalMarketReplayService().replay_g6(db_session,signal_id=signal.id,materialization_id=bridge.id,start=start,replay_end=start+timedelta(minutes=3),provider=PlainProvider(candles))
    event_types=[event.event_type for event in result["events"]]
    assert "TP1" in event_types and event_types[-1]=="TP2"
    final_target = result["events"][-1]
    assert result["run"].result_json["lifecycle_status"]=="CLOSED_TARGETS"
    assert result["run"].termination_reason=="LIFECYCLE_COMPLETED"
    assert result["status"] in {"COMPLETED","COMPLETED_UNVERIFIABLE"}
    assert result["run"].exit_timestamp.replace(tzinfo=UTC)==final_target.event_timestamp.replace(tzinfo=UTC)
    assert result["run"].result_json["exit_timestamp"]==final_target.event_timestamp.isoformat()


def test_active_daily_stop_plus_target_is_unverifiable(db_session):
    signal, bridge = _setup(db_session); signal.decision_timestamp=datetime(2025,1,1,12,tzinfo=UTC); signal.entry=Decimal("100"); signal.stop_loss=Decimal("90"); signal.targets=[{"price":"110","close_percent":100}]
    days=[candle(datetime(2025,1,1,tzinfo=UTC)),candle(datetime(2025,1,2,tzinfo=UTC),111,89)]
    minutes={datetime(2025,1,1,tzinfo=UTC): minute_series(datetime(2025,1,1,12,tzinfo=UTC), datetime(2025,1,2,tzinfo=UTC), 101,99)}
    result=HistoricalMarketReplayService().replay_g6(db_session,signal_id=signal.id,materialization_id=bridge.id,start=signal.decision_timestamp,replay_end=datetime(2025,1,3,tzinfo=UTC),provider=Provider(days,minutes))
    assert result["status"]=="COMPLETED_UNVERIFIABLE"; assert result["run"].result_json["lifecycle_status"]=="CLOSED_UNVERIFIABLE"
