"""Kline-gap edge regression (live 2027-01-02, reviewer 20861).

Eleven scopes stayed fatal with ``missing_klines=1`` after a repair
attempt: a 2h window 2027-01-01T10:00..12:00Z (six symbols) and a
4h window 2026-12-29T20:00..2026-12-30T00:00Z (five symbols).
Both edge candles exist at the source for every symbol (Binance
Futures Vision archive for the 4h window, Spot mirror for the 2h
window; Futures REST was geo-blocked from the diagnostic host), so
the loss was ours, at the window edge:

``calculate_historical_coverage`` judged every window by the
signal-boundary grid ``floor(start) + interval .. end`` even when
``start`` sat exactly on the grid.  For a window of exactly one
interval it therefore demanded the *next* window's opening candle
(12:00 / 00:00) and never required the window's own opening
candle (10:00 / 20:00).  The repair fetchers work half-open
[start, end) -- they return the opening candle and exclude the
closing edge -- so a complete repair still reported exactly one
missing kline, at the closing edge, in every scope.

The detector now evaluates both boundary conventions for a
grid-aligned intraday start: the established signal grid
(candles opening in (start, end], locked by the post-410
regression) and the half-open repair grid [start, end).  A set
complete under either is FULL; otherwise the grid with fewer
missing candles describes the gap.  No interior hole is
forgiven, a set missing both edge candles stays incomplete, and
off-grid starts keep the established shift.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from capitalguard.domain.coverage import (
    CoverageStatus, calculate_historical_coverage)
from capitalguard.infrastructure.market.binance_client import (
    BinanceHistoricalCandle)
from capitalguard.infrastructure.market.historical_ohlcv_provider import (
    BinanceHistoricalOhlcvProvider)

UTC = timezone.utc
# The two live windows, exactly as reported.
WINDOW_2H = (datetime(2027, 1, 1, 10, tzinfo=UTC),
             datetime(2027, 1, 1, 12, tzinfo=UTC), timedelta(hours=2))
WINDOW_4H = (datetime(2026, 12, 29, 20, tzinfo=UTC),
             datetime(2026, 12, 30, 0, tzinfo=UTC), timedelta(hours=4))


def _coverage(window, candle_times):
    start, end, step = window
    return calculate_historical_coverage(
        requested_start=start, requested_end=end,
        candle_times=candle_times, interval=step)


def test_2h_window_half_open_repair_set_is_full():
    start, end, _step = WINDOW_2H
    coverage = _coverage(WINDOW_2H, [start])
    assert coverage.status is CoverageStatus.FULL
    assert coverage.missing_candles == 0
    assert coverage.gaps == ()
    assert coverage.expected_candles == 1
    assert coverage.actual_candles == 1


def test_4h_window_half_open_repair_set_is_full():
    start, end, _step = WINDOW_4H
    coverage = _coverage(WINDOW_4H, [start])
    assert coverage.status is CoverageStatus.FULL
    assert coverage.missing_candles == 0
    assert coverage.gaps == ()
    assert coverage.expected_candles == 1
    assert coverage.actual_candles == 1


def test_signal_boundary_convention_is_preserved():
    # Established post-410 contract: a signal window expects the
    # candles opening in (start, end]; the closing-edge candle
    # completes a one-interval signal window, and a 24h window
    # starting exactly on a minute is complete with the 1440
    # candles opening after the decision instant.
    for window in (WINDOW_2H, WINDOW_4H):
        _start, end, _step = window
        coverage = _coverage(window, [end])
        assert coverage.status is CoverageStatus.FULL
        assert coverage.missing_candles == 0
    start = datetime(2025, 12, 4, 20, 38, tzinfo=UTC)
    minutes = [start + timedelta(minutes=i) for i in range(1, 1441)]
    coverage = calculate_historical_coverage(
        requested_start=start, requested_end=start + timedelta(hours=24),
        candle_times=minutes, interval=timedelta(minutes=1))
    assert coverage.status is CoverageStatus.FULL
    assert coverage.expected_candles == 1440
    assert coverage.actual_candles == 1440


def test_missing_both_edge_candles_stays_incomplete():
    # Interior candles alone complete neither convention.
    start = datetime(2027, 1, 1, 10, tzinfo=UTC)
    coverage = calculate_historical_coverage(
        requested_start=start, requested_end=start + timedelta(hours=3),
        candle_times=[start + timedelta(hours=1),
                      start + timedelta(hours=2)],
        interval=timedelta(hours=1))
    assert coverage.status is not CoverageStatus.FULL
    assert coverage.missing_candles == 1
    assert coverage.coverage_ratio < 1.0


def test_both_edges_present_still_full():
    for window in (WINDOW_2H, WINDOW_4H):
        start, end, _step = window
        coverage = _coverage(window, [start, end])
        assert coverage.status is CoverageStatus.FULL
        assert coverage.missing_candles == 0
        assert coverage.coverage_ratio == 1.0


def test_internal_gap_still_gapped_and_counted():
    start = datetime(2027, 1, 1, 10, tzinfo=UTC)
    coverage = calculate_historical_coverage(
        requested_start=start, requested_end=start + timedelta(hours=3),
        candle_times=[start, start + timedelta(hours=2)],
        interval=timedelta(hours=1))
    assert coverage.status is CoverageStatus.GAPPED
    assert coverage.missing_candles == 1
    assert coverage.gaps == (
        (start + timedelta(hours=1), start + timedelta(hours=2)),)
    assert coverage.coverage_ratio < 1.0


def test_minute_window_half_open_set_is_full_and_hole_counts():
    # The selective-recovery repair set for the 2h window: every
    # 1m candle in [10:00, 12:00), closing edge excluded.
    start, end, _step = WINDOW_2H
    minutes = [start + timedelta(minutes=i) for i in range(120)]
    coverage = calculate_historical_coverage(
        requested_start=start, requested_end=end,
        candle_times=minutes, interval=timedelta(minutes=1))
    assert coverage.status is CoverageStatus.FULL
    assert coverage.missing_candles == 0
    holed = calculate_historical_coverage(
        requested_start=start, requested_end=end,
        candle_times=minutes[:-1], interval=timedelta(minutes=1))
    assert holed.status is not CoverageStatus.FULL
    assert holed.missing_candles == 1


def test_off_grid_start_keeps_established_shift():
    # Decision instant inside a candle: that partial candle does
    # not count, the first full grid candle opens the expected set.
    start = datetime(2027, 1, 1, 10, 0, 30, tzinfo=UTC)
    end = start + timedelta(hours=1)
    minutes = [datetime(2027, 1, 1, 10, 1, tzinfo=UTC)
               + timedelta(minutes=i) for i in range(60)]
    coverage = calculate_historical_coverage(
        requested_start=start, requested_end=end,
        candle_times=minutes, interval=timedelta(minutes=1))
    assert coverage.status is CoverageStatus.FULL
    assert coverage.expected_candles == 60


class _BinanceSemanticsClient:
    """Fake client with Binance's inclusive-end kline semantics:
    every candle whose open time lies in [start, end], capped by
    limit -- the shape the real source returned for both windows."""

    def __init__(self, opens):
        self.opens = opens
        self.calls = []

    def get_historical_ohlcv(self, *, symbol, interval, start, end,
                             market, limit):
        self.calls.append((start, end, limit))
        return [BinanceHistoricalCandle(
            symbol=symbol, market=market, interval=interval,
            open_time=open_time, open=Decimal("100"),
            high=Decimal("101"), low=Decimal("99"),
            close=Decimal("100"), volume=Decimal("1"),
            provider_endpoint="test://binance/klines")
            for open_time in self.opens
            if start <= open_time <= end][:limit]


def test_end_inside_candle_without_complete_candle_is_not_full():
    # Reviewer 20869/20870: the half-open repair grid was built
    # from the ceil expected count without checking that its last
    # candle closes before requested_end, so a window ending 30s
    # into a 1m candle returned FULL 1.0 on a still-open candle.
    # No complete candle inside the window means no FULL.
    start = datetime(2027, 1, 1, 10, tzinfo=UTC)
    coverage = calculate_historical_coverage(
        requested_start=start,
        requested_end=start + timedelta(seconds=30),
        candle_times=[start],
        interval=timedelta(minutes=1))
    assert coverage.status is CoverageStatus.PARTIAL_WINDOW
    assert coverage.missing_candles == 1
    assert coverage.is_complete is False


def test_fractional_interval_window_last_open_is_not_counted():
    # 1.5 and 2.5 interval windows: the last opening candle ends
    # after requested_end, so counting it would declare FULL on
    # an incomplete horizon.  Only complete candles are repair
    # candidates, and they are fewer than the ceil expected.
    start = datetime(2027, 1, 1, 10, tzinfo=UTC)
    for minutes, opens in ((1.5, [0, 1]), (2.5, [0, 1, 2])):
        coverage = calculate_historical_coverage(
            requested_start=start,
            requested_end=start + timedelta(minutes=minutes),
            candle_times=[start + timedelta(minutes=i) for i in opens],
            interval=timedelta(minutes=1))
        assert coverage.status is CoverageStatus.PARTIAL_WINDOW
        assert coverage.missing_candles == 1
        assert coverage.is_complete is False
    # The complete prefix alone does not complete the horizon
    # either: the tail past the last complete candle is uncovered.
    coverage = calculate_historical_coverage(
        requested_start=start,
        requested_end=start + timedelta(minutes=1.5),
        candle_times=[start],
        interval=timedelta(minutes=1))
    assert coverage.status is not CoverageStatus.FULL
    assert coverage.is_complete is False


def test_provider_end_inside_candle_is_not_full():
    # Same horizons through the provider path: the exclusive-end
    # re-evaluation must not rescue a window ending inside a
    # candle -- neither the 30s window with no complete candle
    # nor the 1.5/2.5-interval windows, whose complete prefix it
    # previously truncated to and declared FULL.
    start = datetime(2027, 1, 1, 10, tzinfo=UTC)
    for minutes, opens in ((0.5, [0]), (1.5, [0, 1]), (2.5, [0, 1, 2])):
        client = _BinanceSemanticsClient(
            [start + timedelta(minutes=i) for i in opens])
        provider = BinanceHistoricalOhlcvProvider(client=client)
        _candles, _endpoint, coverage = provider.fetch_with_coverage(
            asset="BTCUSDT", market="FUTURES", interval="1m",
            start=start, end=start + timedelta(minutes=minutes))
        assert coverage.status is CoverageStatus.PARTIAL_WINDOW
        assert coverage.missing_candles == 1
        assert coverage.is_complete is False


def test_repair_fetch_closes_both_live_windows():
    # End to end through the existing provider: the repair fetch
    # for each live window now closes the gap the detector
    # reported, with the opening candle present in the result.
    for window, interval in ((WINDOW_2H, "2h"), (WINDOW_4H, "4h")):
        start, end, _step = window
        client = _BinanceSemanticsClient([start, end])
        provider = BinanceHistoricalOhlcvProvider(client=client)
        candles, _endpoint, coverage = provider.fetch_with_coverage(
            asset="BTCUSDT", market="FUTURES", interval=interval,
            start=start, end=end)
        assert coverage.status is CoverageStatus.FULL
        assert coverage.missing_candles == 0
        assert start in {candle.open_time for candle in candles}
        # The half-open subset the other repair fetchers return is
        # judged complete by the same detector, no closing-edge
        # candle demanded.
        half_open = [candle.open_time for candle in candles
                     if candle.open_time < end]
        assert _coverage(window, half_open).status is \
            CoverageStatus.FULL
