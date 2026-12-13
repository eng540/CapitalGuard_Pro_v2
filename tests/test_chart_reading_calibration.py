"""Axis calibration: deterministic geometry, negative controls (offline)."""
import sys
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from services.chart_reading.calibration import CalibrationError, calibrate  # noqa: E402
from services.chart_reading.models import AxisTick  # noqa: E402


def _ticks(pairs):
    return [AxisTick(py, Decimal(p)) for py, p in pairs]


# Perfect linear axis: price 59000 at y=288.27, 500 per 63.23px downward.
LINEAR = [(288.27, "59000"), (225.04, "59500"), (161.80, "60000"),
          (98.57, "60500"), (35.33, "61000")]
# Perfect log axis (same shape as the ETH fixture).
LOG = [(448.97, "2500"), (320.41, "2800"), (168.94, "3200"), (35.33, "3600")]


def test_linear_fit_recovers_prices():
    cal = calibrate(_ticks(LINEAR))
    assert cal.kind == "linear"
    assert cal.ticks_used == 5
    got = cal.price_at(152.95)  # drawn zone pixel, truth 60070
    assert abs(got - Decimal("60070")) / Decimal("60070") < Decimal("0.002")


def test_log_fit_recovers_prices():
    cal = calibrate(_ticks(LOG))
    assert cal.kind == "log"
    got = cal.price_at(250.0)
    assert Decimal("2500") < got < Decimal("3600")
    # Log mapping must beat linear on log data.
    assert cal.max_loo_error_pct < 1.0


def test_too_few_ticks_rejected():
    with pytest.raises(CalibrationError, match="too_few_ticks"):
        calibrate(_ticks(LINEAR[:2]))


def test_non_monotonic_rejected():
    bad = [(100.0, "60000"), (200.0, "61000"), (300.0, "60500")]
    with pytest.raises(CalibrationError, match="non_monotonic"):
        calibrate(_ticks(bad))


def test_duplicate_pixels_rejected():
    bad = [(100.0, "59000"), (100.0, "59500"), (200.0, "60000")]
    with pytest.raises(CalibrationError, match="duplicate_pixels"):
        calibrate(_ticks(bad))


def test_non_positive_price_rejected():
    bad = [(100.0, "59000"), (200.0, "0"), (300.0, "57000")]
    with pytest.raises(CalibrationError, match="non_positive_price"):
        calibrate(_ticks(bad))


def test_misplaced_tick_label_rejected():
    # One tick's pixel shifted grossly: the axis stops being monotonic.
    bad = list(LINEAR)
    bad[2] = (bad[2][0] + 120.0, bad[2][1])
    with pytest.raises(CalibrationError, match="non_monotonic"):
        calibrate(_ticks(bad))


def test_misread_tick_price_fails_cross_validation():
    # One label read 350 dollars off (half a tick interval): still monotonic,
    # so only leave-one-out cross-validation can catch it.
    bad = list(LINEAR)
    bad[2] = (bad[2][0], "60350")
    with pytest.raises(CalibrationError, match="cross_validation_failed"):
        calibrate(_ticks(bad))
