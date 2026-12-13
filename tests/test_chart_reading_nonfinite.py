"""Nonfinite fail-closed regression tests (independent reviewer probe, r1 C1/C2)."""
import math, sys
from decimal import Decimal
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))
from services.chart_reading.pipeline import run_offline
import pytest

SYMBOLS = {"BTCUSDT"}
BASE = {
    "gate": {"kind": "chart_analysis"},
    "regions": {"title_bar": "BTCUSDT 4h", "watermarks": []},
    "levels": [{"kind": "derived", "pixel_y": 100.0}],
}
GOOD_TICKS = [{"pixel_y": 288.27, "price": "59000"},
              {"pixel_y": 225.04, "price": "59500"},
              {"pixel_y": 161.80, "price": "60000"}]

def run(ticks, levels=None):
    r = dict(BASE)
    r["ticks"] = ticks
    if levels is not None:
        r["levels"] = levels
    return run_offline(r, SYMBOLS.__contains__)

def test_nan_tick_pixel_must_reject():
    ticks = GOOD_TICKS + [{"pixel_y": float("nan"), "price": "60500"}]
    res = run(ticks)
    assert res.rejected is not None, f"NaN tick pixel accepted: {res.levels}"
    for lv in res.levels:
        assert lv.price.is_finite()

def test_inf_tick_pixel_must_reject():
    ticks = GOOD_TICKS + [{"pixel_y": float("inf"), "price": "60500"}]
    res = run(ticks)
    assert res.rejected is not None, f"inf tick pixel accepted: {res.levels}"
    for lv in res.levels:
        assert lv.price.is_finite()

def test_huge_price_must_reject():
    ticks = GOOD_TICKS + [{"pixel_y": 35.33, "price": "1e999"}]
    res = run(ticks)
    assert res.rejected is not None, f"huge price accepted: {res.levels}"
    for lv in res.levels:
        assert lv.price.is_finite()

def test_nan_level_pixel_must_reject():
    res = run(GOOD_TICKS, levels=[{"kind": "derived", "pixel_y": float("nan")}])
    assert res.rejected is not None, f"NaN level pixel accepted: {res.levels}"
    for lv in res.levels:
        assert lv.price.is_finite()


def test_huge_price_with_no_levels_must_reject():
    # Pin (reviewer r2): float-overflow tick price rejects even when the
    # chart carries no derived levels to price.
    ticks = GOOD_TICKS + [{"pixel_y": 35.33, "price": "1e999"}]
    res = run(ticks, levels=[])
    assert res.rejected == "calibration_non_finite_price", res.rejected
    assert res.levels == ()
