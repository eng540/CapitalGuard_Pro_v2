"""Offline chart-reading pipeline over injected vision replies.

The vision model itself is a mocked boundary in this slice: `replies` carries
the model's claimed gate verdict, region texts, axis ticks and drawn geometry.
Everything after that boundary is deterministic and validated here.

The result is chart ANALYSIS only: no entry/stop/target recommendation fields
are produced, and nothing here persists or publishes anything.
"""
from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from .calibration import CalibrationError, calibrate
from .gate import classify_reply
from .identify import identify
from .models import (AxisTick, ChartDateStatus, ChartReadingResult,
                     ExtractedLevel, GateKind, Identification, LevelKind)


def _decimal(value: Any) -> Optional[Decimal]:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def run_offline(
    replies: Mapping[str, Any],
    symbol_supported: Callable[[str], bool],
) -> ChartReadingResult:
    """Run gate -> identify -> calibrate -> extract over mocked model replies.

    Expected reply shapes (the contract a live prompt must satisfy later):
      replies["gate"]:    {"kind": "labeled_signal"|"chart_analysis"|"neither"}
      replies["regions"]: {"title_bar": str|None, "watermarks": [str, ...]}
      replies["ticks"]:   [{"pixel_y": float, "price": str}, ...]
      replies["levels"]:  [{"kind": "stated"|"derived", "price"?: str,
                            "pixel_y"?: float}, ...]
    """
    verdict = classify_reply(replies.get("gate"))
    if verdict.kind is GateKind.LABELED_SIGNAL:
        return ChartReadingResult(
            Identification(None, None, ChartDateStatus.UNKNOWN, None),
            rejected="labeled_signal_routes_to_existing_path")
    if verdict.kind is GateKind.NEITHER:
        return ChartReadingResult(
            Identification(None, None, ChartDateStatus.UNKNOWN, None),
            rejected=f"gate_{verdict.reason or 'neither'}")

    regions = replies.get("regions") or {}
    ident = identify(
        regions.get("title_bar"),
        regions.get("watermarks") or (),
        symbol_supported,
        ChartDateStatus.UNKNOWN,  # undated screenshot: date unknown, explicitly
    )
    if ident.rejected:
        return ChartReadingResult(ident, rejected=ident.rejected)

    raw_ticks = replies.get("ticks") or []
    ticks: List[AxisTick] = []
    for t in raw_ticks:
        if not isinstance(t, Mapping):
            return ChartReadingResult(ident, rejected="malformed_tick")
        price = _decimal(t.get("price"))
        pixel = t.get("pixel_y")
        if price is None or not isinstance(pixel, (int, float)) \
                or not math.isfinite(float(pixel)):
            return ChartReadingResult(ident, rejected="malformed_tick")
        ticks.append(AxisTick(float(pixel), price))
    try:
        cal = calibrate(ticks)
    except CalibrationError as exc:
        return ChartReadingResult(ident, rejected=f"calibration_{exc}")

    flags = []
    levels: List[ExtractedLevel] = []
    for lv in replies.get("levels") or []:
        if not isinstance(lv, Mapping):
            return ChartReadingResult(ident, calibration_kind=cal.kind,
                                      rejected="malformed_level")
        kind_raw = lv.get("kind")
        if kind_raw == LevelKind.STATED.value:
            price = _decimal(lv.get("price"))
            if price is None:
                return ChartReadingResult(ident, calibration_kind=cal.kind,
                                          rejected="malformed_level")
            levels.append(ExtractedLevel(LevelKind.STATED, price, 1.0,
                                         "text_annotation_on_chart"))
        elif kind_raw == LevelKind.DERIVED.value:
            pixel = lv.get("pixel_y")
            if not isinstance(pixel, (int, float)) \
                    or not math.isfinite(float(pixel)):
                return ChartReadingResult(ident, calibration_kind=cal.kind,
                                          rejected="malformed_level")
            try:
                price = cal.price_at(float(pixel))
            except CalibrationError as exc:
                return ChartReadingResult(ident, calibration_kind=cal.kind,
                                          rejected=f"calibration_{exc}")
            confidence = max(0.0, 1.0 - cal.max_loo_error_pct / 100.0)
            levels.append(ExtractedLevel(
                LevelKind.DERIVED, price, round(confidence, 4),
                "drawn_geometry_via_axis_calibration"))
        else:
            return ChartReadingResult(ident, calibration_kind=cal.kind,
                                      rejected="malformed_level")

    if cal.max_loo_error_pct > 0.25:
        flags.append("calibration_low_confidence")
    return ChartReadingResult(
        ident, tuple(levels), cal.kind, cal.max_loo_error_pct, tuple(flags))
