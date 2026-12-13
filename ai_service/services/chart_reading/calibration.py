"""Deterministic price-axis calibration from visible tick labels.

Calibration validity comes ONLY from the tick geometry: at least 3 visible
ticks, strictly monotonic, fitted as linear or log mapping pixel_y -> price,
cross-validated leave-one-out. The current venue price is never consulted and
agreement with it would not be proof of correctness (an undated chart can
differ from the live price in time, not in axis).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import List, Sequence, Tuple

from .models import AxisTick

MIN_TICKS = 3
# Leave-one-out max relative error above this rejects the calibration. Axis
# labels are printed text, so claimed pixel centers should be close: 0.5% of
# price is a generous allowance for label-center jitter, and still catches a
# single misread label (one tick off by half a tick interval).
DEFAULT_LOO_TOLERANCE_PCT = 0.5


class CalibrationError(ValueError):
    pass


@dataclass(frozen=True)
class AxisCalibration:
    kind: str  # "linear" | "log"
    slope: float
    intercept: float
    ticks_used: int
    max_loo_error_pct: float

    def price_at(self, pixel_y: float) -> Decimal:
        if not math.isfinite(pixel_y):
            raise CalibrationError("non_finite_pixel")
        z = self.slope * pixel_y + self.intercept
        value = math.exp(z) if self.kind == "log" else z
        if not math.isfinite(value):
            raise CalibrationError("non_finite_price")
        if value <= 0:
            raise CalibrationError("non_positive_price")
        return Decimal(str(value))


def _fit(transform, xs: Sequence[float], ys: Sequence[float]) -> Tuple[float, float]:
    zs = [transform(y) for y in ys]
    n = len(xs)
    sx, sz = sum(xs), sum(zs)
    sxx = sum(x * x for x in xs)
    sxz = sum(x * z for x, z in zip(xs, zs))
    denom = n * sxx - sx * sx
    if denom == 0:
        raise CalibrationError("degenerate_pixels")
    slope = (n * sxz - sx * sz) / denom
    intercept = (sz - slope * sx) / n
    return slope, intercept


def _loo_max_error_pct(transform, inverse, xs, ys) -> Tuple[float, float, float]:
    """Leave-one-out cross-validation; returns (max error %, slope, intercept)
    for the full fit."""
    n = len(xs)
    worst = 0.0
    for i in range(n):
        sub_x = xs[:i] + xs[i + 1:]
        sub_y = ys[:i] + ys[i + 1:]
        slope, intercept = _fit(transform, sub_x, sub_y)
        pred = inverse(slope * xs[i] + intercept)
        err = abs(pred - ys[i]) / ys[i] * 100.0
        worst = max(worst, err)
    slope, intercept = _fit(transform, xs, ys)
    return worst, slope, intercept


def calibrate(
    ticks: Sequence[AxisTick],
    loo_tolerance_pct: float = DEFAULT_LOO_TOLERANCE_PCT,
) -> AxisCalibration:
    """Fit pixel_y -> price from visible axis ticks.

    Tries linear and log, keeps the better leave-one-out fit. Rejects on too
    few ticks, non-monotonic geometry, non-positive prices, or a best fit that
    still fails cross-validation.
    """
    if len(ticks) < MIN_TICKS:
        raise CalibrationError("too_few_ticks")
    # Fail closed on any non-finite input before it can reach the fit. A huge
    # Decimal ("1e999") is finite as a Decimal but overflows float(); a NaN
    # pixel would pass the <= 0 guards silently.
    raw = []
    for t in ticks:
        if not t.price.is_finite():
            raise CalibrationError("non_finite_price")
        pixel = float(t.pixel_y)
        price = float(t.price)
        if not math.isfinite(pixel):
            raise CalibrationError("non_finite_pixel")
        if not math.isfinite(price):
            raise CalibrationError("non_finite_price")
        raw.append((pixel, price))
    pts = sorted(raw, key=lambda p: p[0])
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    if len(set(xs)) != len(xs):
        raise CalibrationError("duplicate_pixels")
    if any(y <= 0 for y in ys):
        raise CalibrationError("non_positive_price")
    # Pixel y grows downward, so prices must strictly decrease as y grows.
    if any(ys[i] <= ys[i + 1] for i in range(len(ys) - 1)):
        raise CalibrationError("non_monotonic_ticks")

    lin = _loo_max_error_pct(lambda v: v, lambda v: v, xs, ys)
    log = _loo_max_error_pct(math.log, math.exp, xs, ys)
    # Prefer linear unless log is clearly better: with few ticks a wobble can
    # flatter a log fit, and a wrong axis kind misprices every derived level.
    kind, (worst, slope, intercept) = ("linear", lin) if lin[0] <= 2.0 * log[0] else ("log", log)
    if worst > loo_tolerance_pct:
        raise CalibrationError("cross_validation_failed")
    return AxisCalibration(kind, slope, intercept, len(ticks), worst)
