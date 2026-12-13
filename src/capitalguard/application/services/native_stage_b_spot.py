"""Offline-only Spot evidence reader for the existing native evaluator seam.

The transport owns independent provenance. These values do not authenticate a
venue, attest clocks, or select an approved live source. No default wiring.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from capitalguard.application.services.native_stage_b_input import parse_stage_b_trade
from capitalguard.application.services.native_stage_b_recovery import (
    StageBEligibilityBoundary, StageBRecoveryWindow, StageBSeries, StageBStoredAcceptance,
    recover_stage_b_acceptance, stage_b_eligibility_limits,
)


@dataclass(frozen=True)
class SpotEvidenceAnchor:
    item_id: int
    revision: str
    eligible_at: datetime
    symbol: str
    market: str
    generation: int
    handoff_complete: bool


@dataclass(frozen=True)
class SpotObservedHorizon:
    series: StageBSeries
    through: int
    # Bounds of the original acceptance on the venue clock; neither may come
    # from the same result page used to claim the interval is complete.
    earliest_acceptance_us: int
    latest_acceptance_us: int


class OfflineSpotEvidenceReader:
    def __init__(self, *, load_anchor, load_horizon=None, load_trade_rows=None, load_batch=None):
        self.load_anchor = load_anchor
        self.load_horizon = load_horizon
        self.load_trade_rows = load_trade_rows
        self.load_batch = load_batch

    async def recover(self, item_id, revision):
        anchor = self.load_anchor(item_id)
        if (not isinstance(anchor, SpotEvidenceAnchor) or type(item_id) is not int or anchor.item_id != item_id
                or not isinstance(revision, str) or not revision or anchor.revision != revision
                or anchor.handoff_complete is not True or anchor.market != 'Spot'
                or type(anchor.symbol) is not str or not anchor.symbol.strip()
                or type(anchor.generation) is not int or anchor.generation < 0):
            return None
        limits = stage_b_eligibility_limits(anchor.eligible_at)
        if limits is None:
            return None
        series = StageBSeries('binance-spot-individual-trade', 'Spot', anchor.symbol, 'TRADE', anchor.generation)
        if self.load_batch is not None:
            batch = self.load_batch(anchor, series)
            if batch is None:
                return None
            horizon, rows = batch
        else:
            horizon, rows = self.load_horizon(anchor, series), None
        if (not isinstance(horizon, SpotObservedHorizon) or horizon.series != series or type(horizon.through) is not int
                or type(horizon.earliest_acceptance_us) is not int or type(horizon.latest_acceptance_us) is not int):
            return None
        delta = anchor.eligible_at - datetime(1970, 1, 1, tzinfo=timezone.utc)
        original_us = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
        if not 0 < horizon.earliest_acceptance_us <= original_us <= horizon.latest_acceptance_us:
            return None
        points = {}
        if rows is None:
            rows = self.load_trade_rows(anchor, series, horizon.through)
        for row in rows:
            if not isinstance(row, dict) or row.get('time_unit') != 'us':
                return None
            us = row.get('venue_time')
            if type(us) is not int or us <= 0:
                return None
            point = parse_stage_b_trade(series=series, row={**row, 'time_unit': 'ms', 'venue_time': us // 1000})
            if point is None or point.sequence > horizon.through:
                return None
            point = replace(point, venue_ts_us=us)
            old = points.setdefault(point.sequence, point)
            if old != point:
                return None
        ordered = tuple(points[k] for k in sorted(points))
        if not ordered or ordered[-1].sequence != horizon.through or any(
                a.venue_ts_us > b.venue_ts_us for a, b in zip(ordered, ordered[1:])):
            return None
        # Keep the writer's conservative ms bracket and fail closed anywhere in
        # the externally attested uncertainty range. No acceptance rounding.
        earliest = min(horizon.earliest_acceptance_us, limits[0] * 1000)
        latest = max(horizon.latest_acceptance_us, limits[1] * 1000)
        first = next((i for i, p in enumerate(ordered) if p.venue_ts_us >= earliest), len(ordered))
        if not 0 < first < len(ordered) or ordered[first].venue_ts_us <= latest:
            return None
        prefix = ordered[first:]
        cut = StageBEligibilityBoundary(ordered[first - 1], prefix[0])
        stored = StageBStoredAcceptance(revision, limits[1], series, cut)
        window = StageBRecoveryWindow(revision, limits[1], series, horizon.through)
        if recover_stage_b_acceptance(stored=stored, window=window, points=prefix) is None:
            return None
        return item_id, stored, window, prefix
