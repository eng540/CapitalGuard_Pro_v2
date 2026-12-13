"""Chart-reading identification: asset/timeframe from region texts (offline)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from services.chart_reading.identify import identify  # noqa: E402
from services.chart_reading.models import ChartDateStatus, VenueSupport  # noqa: E402

SYMBOLS = {"BTCUSDT", "ETHUSDT"}
supported = SYMBOLS.__contains__


def test_supported_symbol_and_timeframe():
    r = identify("BTCUSDT · 4h · Binance Futures", [], supported)
    assert r.asset == "BTCUSDT"
    assert r.timeframe == "4h"
    assert r.venue_support is VenueSupport.SUPPORTED
    assert r.rejected is None


def test_unsupported_symbol_is_not_nonexistent():
    r = identify("ZKCUSDT · 1h", [], supported)
    assert r.asset == "ZKCUSDT"
    assert r.venue_support is VenueSupport.UNSUPPORTED_FOR_VENUE
    assert r.rejected is None  # carried, not rejected: mismatch != nonexistent


def test_conflicting_watermark_rejects():
    r = identify("BTCUSDT · 4h", ["ETHUSDT"], supported)
    assert r.rejected == "conflicting_watermark"
    assert r.conflicts == ("watermark_conflict:ETHUSDT",)


def test_matching_watermark_is_fine():
    r = identify("BTCUSDT · 4h", ["BTCUSDT"], supported)
    assert r.rejected is None


def test_watermark_alone_never_sets_asset():
    r = identify("4h chart", ["BTCUSDT"], supported)
    assert r.asset is None
    assert r.rejected == "asset_not_identified"


def test_no_title_bar_rejects():
    r = identify(None, [], supported)
    assert r.rejected == "no_title_bar"


def test_timeframe_normalization_and_unknown():
    assert identify("ETHUSDT · 1D", [], supported).timeframe == "1d"
    assert identify("ETHUSDT", [], supported).timeframe is None  # never guessed


def test_chart_date_unknown_by_default():
    r = identify("BTCUSDT · 4h", [], supported)
    assert r.chart_date_status is ChartDateStatus.UNKNOWN


def test_ambiguous_title_bar_rejects():
    # Pin (reviewer r2): a title bar naming two pairs fails closed.
    r = identify("BTCUSDT / ETHUSDT 4h comparison", [], supported)
    assert r.rejected == "ambiguous_title_bar"
    assert r.asset is None
    assert "title_pairs:BTCUSDT" in r.conflicts
    assert "title_pairs:ETHUSDT" in r.conflicts
