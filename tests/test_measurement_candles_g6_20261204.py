from datetime import datetime, timedelta, timezone
from decimal import Decimal
from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService
from tests.test_g6_annual_macro_replay import _setup
from tests.test_g6_lifecycle_contract import Provider, candle, minute_series
UTC = timezone.utc


def test_adaptive_replay_returns_minute_candles_for_mfe_mae(db_session):
    signal, bridge = _setup(db_session); signal.decision_timestamp=datetime(2025,11,23,18,54,40,tzinfo=UTC); signal.entry=Decimal("98000"); signal.stop_loss=Decimal("97000"); signal.targets=[{"price":"99000","close_percent":50},{"price":"100000","close_percent":50}]
    days=[candle(datetime(2025,11,23,tzinfo=UTC),90000,88000),candle(datetime(2025,11,24,tzinfo=UTC),89228,87000),candle(datetime(2025,11,25,tzinfo=UTC),90000,88000)]
    day0_start=datetime(2025,11,23,tzinfo=UTC); day0_end=datetime(2025,11,24,tzinfo=UTC)
    minutes={day0_start: minute_series(datetime(2025,11,23,18,54,40,tzinfo=UTC), day0_end, 90000, 88000)}
    result=HistoricalMarketReplayService().replay_g6(db_session,signal_id=signal.id,materialization_id=bridge.id,start=signal.decision_timestamp,replay_end=datetime(2025,11,25,tzinfo=UTC),provider=Provider(days,minutes))
    assert result.get('measurement_candles'), 'minute candles must reach measure() so MFE/MAE is not shown unavailable'
    assert all(hasattr(c, 'high') and hasattr(c, 'low') for c in result['measurement_candles'])
