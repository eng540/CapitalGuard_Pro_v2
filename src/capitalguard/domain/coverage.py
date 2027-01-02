from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Iterable


class CoverageStatus(str, Enum):
    FULL = "FULL"
    PARTIAL_WINDOW = "PARTIAL_WINDOW"
    GAPPED = "GAPPED"
    UNAVAILABLE = "UNAVAILABLE"


INTERVAL_DELTAS = {
    "1m": timedelta(minutes=1),
    "3m": timedelta(minutes=3),
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "30m": timedelta(minutes=30),
    "1h": timedelta(hours=1),
    "2h": timedelta(hours=2),
    "4h": timedelta(hours=4),
    "6h": timedelta(hours=6),
    "8h": timedelta(hours=8),
    "12h": timedelta(hours=12),
    "1d": timedelta(days=1),
}


@dataclass(frozen=True)
class HistoricalCoverage:
    requested_start: datetime
    requested_end: datetime
    actual_start: datetime | None
    actual_end: datetime | None
    expected_candles: int
    actual_candles: int
    coverage_ratio: float
    status: CoverageStatus
    gaps: tuple[tuple[datetime, datetime], ...] = ()
    interval: timedelta = timedelta(minutes=1)

    @property
    def is_complete(self) -> bool:
        return self.status is CoverageStatus.FULL and self.coverage_ratio >= 0.999

    @property
    def missing_candles(self) -> int:
        return sum(int((gap_end - gap_start) / self.interval) for gap_start, gap_end in self.gaps)


def interval_delta(interval: str) -> timedelta:
    try:
        return INTERVAL_DELTAS[interval.strip()]
    except KeyError as exc:
        raise ValueError(f"Unsupported historical interval: {interval}") from exc


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("Historical coverage timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


def _floor_to_grid(value: datetime, interval: timedelta) -> datetime:
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    normalized = _utc(value)
    return epoch + ((normalized - epoch) // interval) * interval


def _expected_market_grid(*, requested_start: datetime, requested_end: datetime, interval: timedelta) -> tuple[datetime, datetime, list[datetime]]:
    start = _utc(requested_start)
    end = _utc(requested_end)
    floor_start = _floor_to_grid(start, interval)
    # Established signal-boundary grid: for intraday intervals the
    # first expected candle opens after the requested start (the
    # candle containing a decision instant is partial and does not
    # count); a daily candle opened exactly at the start counts.
    # calculate_historical_coverage additionally recognises the
    # half-open repair grid for grid-aligned intraday starts --
    # see the comment there.
    market_grid_start = (
        floor_start
        if interval >= timedelta(days=1) and start == floor_start
        else floor_start + interval
    )
    duration = end - start
    expected_count = int((duration + interval - timedelta(microseconds=1)) // interval)
    expected_count = max(0, expected_count)
    market_grid_end = (
        market_grid_start + interval * (expected_count - 1)
        if expected_count
        else market_grid_start - interval
    )
    expected = [market_grid_start + interval * index for index in range(expected_count)]
    return market_grid_start, market_grid_end, expected


def calculate_historical_coverage(*, requested_start: datetime, requested_end: datetime, candle_times: Iterable[datetime], interval: timedelta) -> HistoricalCoverage:
    start = _utc(requested_start)
    end = _utc(requested_end)
    if start >= end:
        raise ValueError("Historical coverage bounds are invalid")
    if interval.total_seconds() <= 0:
        raise ValueError("Historical coverage interval must be positive")

    market_grid_start, market_grid_end, expected_times = _expected_market_grid(
        requested_start=start, requested_end=end, interval=interval
    )
    expected = len(expected_times)
    normalized_times = {_utc(item) for item in candle_times if start <= _utc(item) <= end}
    observed = sorted(normalized_times)
    if not observed:
        return HistoricalCoverage(start, end, None, None, expected, 0, 0.0, CoverageStatus.UNAVAILABLE, interval=interval)

    actual_start, actual_end = observed[0], observed[-1]

    # Two boundary conventions meet in this detector.  Signal
    # windows use the established grid above: candles opening in
    # (start, end], so an aligned start expects start+interval
    # first and the closing-edge candle last.  Repair/gap windows
    # are half-open [start, end): the fetchers return the opening
    # candle and exclude the closing edge, which belongs to the
    # next window.  Judging a complete half-open repair set by the
    # signal grid alone reported exactly one missing kline -- the
    # closing edge -- in every scope (live 2027-01-02, eleven
    # scopes, 2h and 4h windows of exactly one interval).  For a
    # grid-aligned intraday start both grids are therefore
    # evaluated: a set complete under either convention is FULL,
    # otherwise the grid with fewer missing candles describes the
    # gap (ties keep the established signal grid).  No interior
    # hole is forgiven under either grid, a set missing both edge
    # candles stays incomplete, and off-grid starts and daily
    # candles keep their established single grid.
    candidate_grids = [(market_grid_start, market_grid_end, expected_times)]
    if start == _floor_to_grid(start, interval) and interval < timedelta(days=1) and expected:
        # Repair candidates are only candles complete inside the
        # window: a half-open candle counts only when it closes at
        # or before requested_end (the established exclusive-end
        # microsecond, e.g. a full day ending 23:59:59.999999,
        # still counts its last candle).  ``expected`` is a ceil of
        # the duration, so a window ending inside a candle -- 30s
        # into a 1m candle, or 1.5 intervals long -- has fewer
        # complete repair candles than expected and must not be
        # judged FULL on the still-open last candle; with no
        # complete candle at all there is no repair candidate.
        half_open_times = [
            start + interval * index
            for index in range(expected)
            if start + interval * (index + 1) - timedelta(microseconds=1) <= end
        ]
        if len(half_open_times) == expected:
            candidate_grids.append((half_open_times[0], half_open_times[-1], half_open_times))

    def _evaluate(grid_start, grid_end, grid_times):
        grid_set = set(grid_times)
        grid_missing = sorted(grid_set - normalized_times)
        grid_gaps: list[tuple[datetime, datetime]] = []
        if grid_missing:
            gap_start = previous = grid_missing[0]
            for timestamp in grid_missing[1:]:
                if timestamp != previous + interval:
                    grid_gaps.append((gap_start, previous + interval))
                    gap_start = timestamp
                previous = timestamp
            grid_gaps.append((gap_start, previous + interval))
        boundaries_complete = (
            bool(grid_times)
            and actual_start <= grid_start
            and actual_end >= grid_end
        )
        if boundaries_complete and grid_missing:
            grid_status = CoverageStatus.GAPPED
            # F-26: with a hole, a candle outside the expected grid (the start instant) must not fill it in the
            # count: a gapped window never reports 1.0. Windows without holes keep the established count.
            grid_actual = len(normalized_times & grid_set)
        elif boundaries_complete:
            grid_status = CoverageStatus.FULL
            grid_actual = min(len(observed), expected)
        else:
            grid_status = CoverageStatus.PARTIAL_WINDOW
            grid_actual = min(len(observed), expected)
        return grid_status, grid_actual, tuple(grid_gaps), len(grid_missing)

    evaluations = [_evaluate(*grid) for grid in candidate_grids]
    full = [item for item in evaluations if item[0] is CoverageStatus.FULL]
    if full:
        status, actual, gaps, _missing_count = full[0]
    else:
        status, actual, gaps, _missing_count = min(
            evaluations, key=lambda item: item[3]
        )

    ratio = min(1.0, actual / expected) if expected else 0.0
    return HistoricalCoverage(
        requested_start=start,
        requested_end=end,
        actual_start=actual_start,
        actual_end=actual_end,
        expected_candles=expected,
        actual_candles=actual,
        coverage_ratio=ratio,
        status=status,
        gaps=tuple(gaps),
        interval=interval,
    )
