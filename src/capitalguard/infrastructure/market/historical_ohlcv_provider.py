from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging

from capitalguard.application.services.historical_market_replay_service import MarketCandle
from capitalguard.domain.coverage import HistoricalCoverage, calculate_historical_coverage, interval_delta

from .binance_client import BinanceClient, MAX_KLINES_LIMIT


PROVIDER_PAGE_LIMIT = 1000
logger = logging.getLogger(__name__)
DEFAULT_MAX_PAGES = 1000


class BinanceHistoricalOhlcvProvider:
    """Canonical historical OHLCV acquisition with pagination and coverage evidence."""

    def __init__(self, client: BinanceClient | None = None, *, max_pages: int = DEFAULT_MAX_PAGES):
        if max_pages < 1:
            raise ValueError("max_pages must be positive")
        self.client = client or BinanceClient()
        self.max_pages = max_pages

    @staticmethod
    def _normalize_bounds(start: datetime, end: datetime) -> tuple[datetime, datetime]:
        if start.tzinfo is None or end.tzinfo is None:
            raise ValueError("Historical bounds must be timezone-aware")
        start_utc = start.astimezone(timezone.utc)
        end_utc = end.astimezone(timezone.utc)
        if start_utc >= end_utc:
            raise ValueError("Historical bounds are invalid")
        return start_utc, end_utc

    def fetch_with_coverage(
        self,
        *,
        asset: str,
        market: str | None,
        interval: str,
        start: datetime,
        end: datetime,
        limit: int = MAX_KLINES_LIMIT,
        deadline: datetime | None = None,
    ) -> tuple[list[MarketCandle], str, HistoricalCoverage]:
        from capitalguard.application.services.historical_ai_shadow import AUDIT_DEADLINE
        token = AUDIT_DEADLINE.set(deadline) if deadline is not None else None
        try:
            return self._fetch_with_coverage_inner(asset=asset, market=market, interval=interval,
                                                   start=start, end=end, limit=limit,
                                                   deadline=deadline or AUDIT_DEADLINE.get())
        finally:
            if token is not None:
                AUDIT_DEADLINE.reset(token)

    def _fetch_with_coverage_inner(self, *, asset, market, interval, start, end, limit, deadline):
        start_utc, end_utc = self._normalize_bounds(start, end)
        interval_duration = interval_delta(interval)
        request_limit = min(max(1, int(limit)), PROVIDER_PAGE_LIMIT)
        market_kind = "FUTURES" if str(market or "").upper().startswith("FUTURES") else "SPOT"
        logger.info(
            "Historical OHLCV preflight: symbol=%r market=%s interval=%s "
            "start=%s start_ms=%d end=%s end_ms=%d limit=%d",
            asset, market_kind, interval, start_utc.isoformat(), int(start_utc.timestamp() * 1000),
            end_utc.isoformat(), int(end_utc.timestamp() * 1000), request_limit,
        )

        candles_by_time: dict[datetime, MarketCandle] = {}
        endpoint = ""
        cursor = start_utc

        for _ in range(self.max_pages):
            if deadline is not None and datetime.now(timezone.utc) >= deadline:
                # Each page is a new request: the caller's deadline binds
                # every page send, not only the first.
                raise TimeoutError("historical OHLCV deadline")
            if cursor > end_utc:
                break
            # The client rejects a start==end request, so an exact page-multiple gap used to
            # fail here instead of completing. Ask for one extra interval and keep only the
            # candles inside the requested window (inclusive boundary contract preserved).
            request_end = end_utc if cursor < end_utc else end_utc + interval_duration
            # Deadline is checked from the calling context before every
            # actual send in the client; no shared-client hook state.
            records = self.client.get_historical_ohlcv(
                symbol=asset,
                interval=interval,
                start=cursor,
                end=request_end,
                market=market_kind,
                limit=request_limit,
            )
            records = [r for r in records if r.open_time <= end_utc]
            if not records:
                break

            for record in records:
                candle = MarketCandle(
                    asset=record.symbol,
                    market=market,
                    open_time=record.open_time,
                    open=record.open,
                    high=record.high,
                    low=record.low,
                    close=record.close,
                    volume=record.volume,
                    data_source=f"BINANCE_{record.market}",
                )
                candles_by_time[record.open_time] = candle
                endpoint = record.provider_endpoint

            last_open = records[-1].open_time
            next_cursor = last_open + interval_duration
            if next_cursor <= cursor:
                break
            cursor = next_cursor
            if last_open >= end_utc:
                break

        candles = sorted(candles_by_time.values(), key=lambda candle: candle.open_time)
        coverage = calculate_historical_coverage(
            requested_start=start_utc,
            requested_end=end_utc,
            candle_times=(candle.open_time for candle in candles),
            interval=interval_duration,
        )
        coverage = self._exclusive_end_intraday_coverage(coverage, candles, start_utc, end_utc, interval_duration)
        return candles, endpoint, coverage

    @staticmethod
    def _exclusive_end_intraday_coverage(coverage, candles, start_utc, end_utc, interval_duration):
        """Intraday windows are asked with an exclusive end (23:59:59.999999 for a full day), so the candle that OPENS at the
        window start belongs to the window and the one that opens at the end boundary does not. The coverage grid labels
        the other way round (start+1m..end), which made every complete multi-day minute fetch look PARTIAL_WINDOW (1440 of 1440
        candles) and turned every post-activation old replay into 'open / data ended'. Re-evaluate by open time ONLY when
        every open minute inside the window is present; any real gap keeps the original verdict."""
        if interval_duration >= timedelta(days=1) or not candles:
            return coverage
        step = interval_duration
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        steps = -((epoch - start_utc) // step)  # ceil((start - epoch) / step)
        first = epoch + step * steps
        last_steps = (end_utc - epoch) // step
        last = epoch + step * last_steps
        if last + step - timedelta(microseconds=1) > end_utc:
            last -= step  # the candle opened at `last` would still be running at the exclusive end
        if last < first:
            return coverage
        # Re-evaluate only a horizon that actually ends at a candle
        # boundary: the half-open end itself, or its established
        # exclusive microsecond.  A window ending inside a candle
        # (e.g. 1.5 intervals) keeps the detector's verdict --
        # truncating it to the complete prefix would declare FULL
        # on an incomplete horizon (reviewer 20869/20870).
        if end_utc not in (last + step, last + step - timedelta(microseconds=1)):
            return coverage
        expected = int((last - first) // step) + 1
        opens = {candle.open_time for candle in candles}
        if any((first + step * index) not in opens for index in range(expected)):
            return coverage
        return calculate_historical_coverage(
            requested_start=first - timedelta(microseconds=1),
            requested_end=last + step - timedelta(microseconds=1),
            candle_times=(first + step * index for index in range(expected)),
            interval=step,
        )

    def fetch_daily(
        self,
        *,
        asset: str,
        market: str | None,
        start: datetime,
        end: datetime,
        limit: int = 365,
        deadline: datetime | None = None,
    ) -> tuple[list[MarketCandle], str, HistoricalCoverage]:
        """Fetch daily candles on Binance's UTC day-open grid.

        The replay horizon is preserved. Only the request start is aligned to
        00:00 UTC; flooring the end back to midnight can collapse a same-day
        replay into an invalid request and prevent the minute drill-down from
        ever running.
        """
        start_utc, end_utc = self._normalize_bounds(start, end)
        aligned_start = start_utc.replace(hour=0, minute=0, second=0, microsecond=0)
        if end_utc == end_utc.replace(hour=0, minute=0, second=0, microsecond=0):
            # An end exactly on a UTC midnight is the NEXT window's first daily candle (windows are chunked back to back).
            # The provider treats end as inclusive, so after the last candle its paging would request start == end and the
            # bounds validator rejects it (old posts spanning more than one 365-day chunk). Keep the window to the day before.
            end_utc = end_utc - timedelta(microseconds=1)
        return self.fetch_with_coverage(
            asset=asset,
            market=market,
            interval="1d",
            start=aligned_start,
            end=end_utc,
            limit=min(max(1, int(limit)), 365),
            deadline=deadline,
        )

    def fetch_minute_day(
        self,
        *,
        asset: str,
        market: str | None,
        start: datetime,
        end: datetime,
        deadline: datetime | None = None,
    ) -> tuple[list[MarketCandle], str, HistoricalCoverage]:
        """Fetch exactly one bounded critical-day minute window; never targets the next day."""
        start_utc, end_utc = self._normalize_bounds(start, end)
        day_end = start_utc.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        # Floor to the completed-minute grid FIRST, then step back one microsecond so the still-open minute is excluded.
        # (Flooring after the step lost a whole minute: a post made in the last completed minute got start >= end.)
        bounded_end = min(end_utc, day_end).replace(second=0, microsecond=0) - timedelta(microseconds=1)
        return self.fetch_with_coverage(
            asset=asset,
            market=market,
            interval="1m",
            start=start_utc,
            end=bounded_end,
            limit=PROVIDER_PAGE_LIMIT,
            deadline=deadline,
        )

    def fetch(
        self,
        *,
        asset: str,
        market: str | None,
        interval: str,
        start: datetime,
        end: datetime,
        limit: int = MAX_KLINES_LIMIT,
        deadline: datetime | None = None,
    ) -> tuple[list[MarketCandle], str]:
        """Backward-compatible G6 provider contract; coverage is available via fetch_with_coverage."""
        candles, endpoint, _coverage = self.fetch_with_coverage(
            asset=asset,
            market=market,
            interval=interval,
            start=start,
            end=end,
            limit=limit,
            deadline=deadline,
        )
        return candles, endpoint
