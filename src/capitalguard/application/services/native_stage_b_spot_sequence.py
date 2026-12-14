"""Sequence evidence for the existing native Spot evaluator, not an execution clock."""
from dataclasses import replace

from capitalguard.application.services.native_stage_b_input import parse_stage_b_trade
from capitalguard.application.services.native_stage_b_recovery import (
    StageBEligibilityBoundary, StageBRecoveryWindow, StageBSeries, StageBStoredAcceptance,
    is_native_spot_sequence_fence, recover_stage_b_acceptance,
)


def verified_sequence_points(symbol, verified_page):
    series = StageBSeries('binance-spot-individual-trade', 'Spot', symbol, 'TRADE', 0)
    through, rows = verified_page
    result = []
    for row in rows:
        micros = row['venue_time']
        point = parse_stage_b_trade(series=series, row={**row, 'venue_time': micros // 1000, 'time_unit': 'ms'})
        if point is None:
            return ()
        result.append(replace(point, venue_ts_us=micros))
    return tuple(result) if result and result[-1].sequence == through else ()


def recover_after_sequence(item_id, revision, points, marker, point_record):
    """Re-prove the same exact fence on a later contiguous venue page."""
    if not isinstance(marker, dict) or marker.get('revision') != revision:
        return None
    record = marker.get('point')
    if not isinstance(record, dict) or type(record.get('sequence')) is not int:
        return None
    offset = next((i for i, p in enumerate(points) if p.sequence == record['sequence']), None)
    if offset is None or offset + 1 >= len(points):
        return None
    fence = points[offset]
    if point_record(fence) != record or not is_native_spot_sequence_fence(fence, fence.series.symbol):
        return None
    suffix = points[offset + 1:]
    stored = StageBStoredAcceptance(revision, None, fence.series, StageBEligibilityBoundary(fence, suffix[0]))
    window = StageBRecoveryWindow(revision, None, fence.series, suffix[-1].sequence)
    if recover_stage_b_acceptance(stored=stored, window=window, points=suffix) is None:
        return None
    return item_id, stored, window, suffix


class NativeSpotSequenceDispatch:
    """Adapt verified native Spot pages to the same Lifecycle writer."""

    def __init__(self, lifecycle, read_scope, write_scope):
        self.lifecycle = lifecycle
        self.read_scope = read_scope
        self.write_scope = write_scope

    def snapshot(self):
        from sqlalchemy import select
        from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum

        with self.read_scope() as session:
            return tuple(session.execute(select(Recommendation.id, Recommendation.native_acceptance_revision)
                .where(Recommendation.asset == 'BTCUSDT', Recommendation.market == 'Spot',
                       Recommendation.native_order_kind == 'BREAKOUT', Recommendation.is_shadow.is_(False),
                       Recommendation.status.in_((RecommendationStatusEnum.PENDING, RecommendationStatusEnum.ACTIVE)))
                .order_by(Recommendation.id)).tuples().all())

    async def apply(self, committed, points):
        from sqlalchemy.exc import SQLAlchemyError

        if not points:
            return
        for item_id, revision in committed:
            try:
                with self.write_scope() as session:
                    rec = self.lifecycle.repo.get(session, item_id)
                    if rec is None or rec.native_acceptance_revision != revision:
                        continue
                    progress = rec.native_entry_progress
                    if progress is None:
                        await self.lifecycle.bind_native_spot_sequence(session, item_id, revision=revision, fence=points[-1])
                        continue
                    if not isinstance(progress, dict):
                        continue
                    evidence = recover_after_sequence(item_id, revision, points, progress.get('sequence_fence'),
                                                      self.lifecycle._native_stage_b_point_record)
                    if evidence is None:
                        continue
                    _, stored, window, suffix = evidence
                    await self.lifecycle.stage_native_stage_b(session, item_id, revision=revision,
                                                             evidence_item_id=item_id, stored=stored,
                                                             window=window, points=suffix)
            except SQLAlchemyError:
                # A conflicting or unavailable row must not stop another acceptance.
                continue
