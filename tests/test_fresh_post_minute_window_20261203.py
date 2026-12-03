from datetime import datetime, timedelta, timezone
from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider


class _Client:
    def __init__(self): self.calls = []
    def get_historical_ohlcv(self, **kw):
        self.calls.append(kw)
        if kw["start"] >= kw["end"]:
            raise AssertionError("bounds invalid")
        return []


def _provider():
    p = BinanceHistoricalOhlcvProvider.__new__(BinanceHistoricalOhlcvProvider)
    p.client = _Client(); p.max_pages = 3
    return p


def test_post_in_last_completed_minute_gives_valid_bounds():
    p = _provider()
    start = datetime(2026, 12, 3, 12, 29, 54, tzinfo=timezone.utc)
    end = datetime(2026, 12, 3, 12, 30, 0, tzinfo=timezone.utc)  # minute-aligned window end from the planner
    try:
        p.fetch_minute_day(asset="BTCUSDT", market="FUTURES", start=start, end=end)
    except Exception as exc:  # a coverage/empty outcome is fine, an invalid-bounds error is not
        assert "bounds" not in str(exc).lower(), exc
    assert p.client.calls and p.client.calls[0]["end"] < end and p.client.calls[0]["start"] < p.client.calls[0]["end"]


def test_open_minute_is_excluded():
    p = _provider()
    start = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 12, 3, 12, 30, 8, tzinfo=timezone.utc)
    try:
        p.fetch_minute_day(asset="BTCUSDT", market="FUTURES", start=start, end=end)
    except Exception:
        pass
    assert p.client.calls[0]["end"] == datetime(2026, 12, 3, 12, 29, 59, 999999, tzinfo=timezone.utc)
