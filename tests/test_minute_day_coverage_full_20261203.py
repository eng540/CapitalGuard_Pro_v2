from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from capitalguard.domain.coverage import CoverageStatus, calculate_historical_coverage
from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider as P

U = timezone.utc
M = timedelta(minutes=1)


def _run(start, end, opens):
    cov = calculate_historical_coverage(requested_start=start, requested_end=end, candle_times=opens, interval=M)
    candles = [SimpleNamespace(open_time=t) for t in opens]
    return cov, P._exclusive_end_intraday_coverage(cov, candles, start, end, M)


def test_full_day_1440_of_1440_is_full():
    s = datetime(2024, 10, 21, tzinfo=U)
    opens = [s + M * i for i in range(1440)]
    old, new = _run(s, s + timedelta(days=1) - timedelta(microseconds=1), opens)
    # Since the kline-gap edge fix (2027-01-02) the detector itself
    # judges the aligned half-open day complete; the provider's
    # exclusive-end re-evaluation agrees instead of rescuing it.
    assert old.status is CoverageStatus.FULL
    assert new.status is CoverageStatus.FULL and new.actual_candles == 1440


def test_day_zero_off_grid_start_is_full():
    s = datetime(2024, 10, 20, 22, 0, 51, tzinfo=U)
    end = datetime(2024, 10, 21, tzinfo=U) - timedelta(microseconds=1)
    opens = [datetime(2024, 10, 20, 22, 1, tzinfo=U) + M * i for i in range(119)]
    _, new = _run(s, end, opens)
    assert new.status is CoverageStatus.FULL


def test_real_gap_stays_partial():
    s = datetime(2024, 10, 21, tzinfo=U)
    opens = [s + M * i for i in range(1440) if i != 700]
    _, new = _run(s, s + timedelta(days=1) - timedelta(microseconds=1), opens)
    assert new.status is not CoverageStatus.FULL


import pytest

DAY_END = datetime(2024, 10, 22, tzinfo=U) - timedelta(microseconds=1)
DAY = datetime(2024, 10, 21, tzinfo=U)


@pytest.mark.parametrize("missing", [0, 1439, 0.5])
def test_gap_at_first_or_last_minute_is_not_full(missing):
    idx = [i for i in range(1440) if i != missing] if missing != 0.5 else list(range(1439))
    _, new = _run(DAY, DAY_END, [DAY + M * i for i in idx])
    assert new.status is not CoverageStatus.FULL


def test_1439_of_1440_is_not_full():
    _, new = _run(DAY, DAY_END, [DAY + M * i for i in range(1439)])
    assert new.status is not CoverageStatus.FULL


@pytest.mark.parametrize("minutes", [5, 15])
def test_other_intraday_intervals(minutes):
    step = timedelta(minutes=minutes)
    n = 1440 // minutes
    opens = [DAY + step * i for i in range(n)]
    cov = calculate_historical_coverage(requested_start=DAY, requested_end=DAY_END, candle_times=opens, interval=step)
    cs = [SimpleNamespace(open_time=t) for t in opens]
    assert P._exclusive_end_intraday_coverage(cov, cs, DAY, DAY_END, step).status is CoverageStatus.FULL
    cs2 = [c for c in cs if c.open_time != opens[-1]]
    cov2 = calculate_historical_coverage(requested_start=DAY, requested_end=DAY_END, candle_times=[c.open_time for c in cs2], interval=step)
    assert P._exclusive_end_intraday_coverage(cov2, cs2, DAY, DAY_END, step).status is not CoverageStatus.FULL
