"""Chart-reading slice (local candidate, offline).

Reads structural information from chart images: gate classification,
asset/timeframe identification, and deterministic price-axis calibration.

Scope boundaries (owner requirement, 2026-11-30):
- This slice READS drawn chart structure. It does not generate new
  technical-analysis judgments and never emits recommendation fields
  (entry/stop/targets) that could be traded.
- Chart date is explicit: KNOWN or UNKNOWN. Current venue price is never
  treated as ground truth for an undated screenshot.
- A symbol-list mismatch means UNSUPPORTED_FOR_VENUE, never "asset does
  not exist".
"""
