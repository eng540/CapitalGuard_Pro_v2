"""Shared types for the chart-reading slice."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Optional, Tuple


class GateKind(str, Enum):
    LABELED_SIGNAL = "labeled_signal"      # existing labeled-signal vision path
    CHART_ANALYSIS = "chart_analysis"      # new chart-reading path
    NEITHER = "neither"


class ChartDateStatus(str, Enum):
    KNOWN = "known"
    UNKNOWN = "unknown"


class VenueSupport(str, Enum):
    SUPPORTED = "supported"
    # A symbol-list mismatch is unsupported-for-this-venue, never proof the
    # asset does not exist.
    UNSUPPORTED_FOR_VENUE = "unsupported_for_venue"


class LevelKind(str, Enum):
    STATED = "stated"    # written on the chart by the analyst (text annotation)
    DERIVED = "derived"  # read from drawn geometry via axis calibration


@dataclass(frozen=True)
class GateVerdict:
    kind: GateKind
    reason: str = ""


@dataclass(frozen=True)
class AxisTick:
    pixel_y: float
    price: Decimal


@dataclass(frozen=True)
class Identification:
    asset: Optional[str]
    timeframe: Optional[str]  # None => unknown; never guessed
    chart_date_status: ChartDateStatus
    venue_support: Optional[VenueSupport]
    conflicts: Tuple[str, ...] = ()
    rejected: Optional[str] = None  # machine-readable reason when rejected


@dataclass(frozen=True)
class ExtractedLevel:
    kind: LevelKind
    price: Decimal
    confidence: float
    evidence: str  # what it was read from (never an analyst claim)


@dataclass(frozen=True)
class ChartReadingResult:
    identification: Identification
    levels: Tuple[ExtractedLevel, ...] = ()
    calibration_kind: Optional[str] = None
    calibration_max_loo_error_pct: Optional[float] = None
    flags: Tuple[str, ...] = ()
    rejected: Optional[str] = None
