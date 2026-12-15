"""Sequence evidence for the existing native Spot evaluator, not an execution clock."""
import asyncio
from dataclasses import replace

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from capitalguard.domain.entities import UserType
from capitalguard.domain.native_spot_paper import PAPER_REVISION_PREFIX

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

    def __init__(self, lifecycle, read_scope, write_scope, *, paper_analyst, writer_fence=None):
        self.lifecycle = lifecycle
        self.read_scope = read_scope
        self.write_scope = write_scope
        self.paper_analyst = paper_analyst
        self.writer_fence = writer_fence
        self._closing = False
        self._writer = None

    def close_admission(self):
        # Called on the API loop before cancelling the owning probe task.
        self._closing = True

    async def drain(self):
        writer = self._writer
        if writer is not None:
            # Waiting must not cancel the executor future. A SQL call already
            # running can still commit, and the service must not report stopped
            # until its transaction has committed or rolled back and closed.
            await asyncio.wait((writer,))

    def acceptance_order_verified_any(self):
        """True only when at least one paper case carries a durable acceptance-order marker
        matching its current acceptance revision. Read-side aggregation for /ready; never a write."""
        from sqlalchemy import select
        from capitalguard.infrastructure.db.models import Recommendation

        with self.read_scope() as session:
            self._bound_transaction(session)
            row = session.execute(
                select(Recommendation.id).where(
                    Recommendation.native_acceptance_revision.startswith(PAPER_REVISION_PREFIX),
                    Recommendation.native_entry_progress['acceptance_order']['revision'].as_string()
                    == Recommendation.native_acceptance_revision,
                ).limit(1)).first()
            return row is not None

    @staticmethod
    def _observe_writer_result(writer):
        # If the probe timed out, it no longer awaits this result. Consume the
        # exception to avoid losing it as an unhandled future; an attached
        # caller still gets it from its own shielded await.
        if not writer.cancelled():
            writer.exception()

    @staticmethod
    def _bound_transaction(session):
        if session.get_bind().dialect.name != 'postgresql':
            raise SQLAlchemyError('Native Spot sequence requires PostgreSQL')
        session.execute(text("SET LOCAL statement_timeout = '1s'"))
        session.execute(text("SET LOCAL lock_timeout = '250ms'"))

    def snapshot(self):
        from sqlalchemy import select
        from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum, User

        with self.read_scope() as session:
            self._bound_transaction(session)
            return tuple(session.execute(select(Recommendation.id, Recommendation.native_acceptance_revision)
                .join(User, User.id == Recommendation.analyst_id)
                .where(User.telegram_user_id == self.paper_analyst, User.user_type == UserType.ANALYST,
                       Recommendation.native_acceptance_revision.startswith(PAPER_REVISION_PREFIX), Recommendation.asset == 'BTCUSDT', Recommendation.market == 'Spot',
                       Recommendation.native_order_kind == 'BREAKOUT', Recommendation.is_shadow.is_(False),
                       Recommendation.status.in_((RecommendationStatusEnum.PENDING, RecommendationStatusEnum.ACTIVE)))
                .order_by(Recommendation.id)).tuples().all())

    async def apply(self, committed, points, *, claim=None):
        if not points:
            return
        loop = asyncio.get_running_loop()
        for item_id, revision in committed:
            if self._closing or (self._writer is not None and not self._writer.done()):
                return
            # One independently committed writer at a time. Timing out the
            # network/probe await does not give another page ownership of it.
            self._writer = loop.run_in_executor(None, self._apply_sync, item_id, revision, points, claim)
            self._writer.add_done_callback(self._observe_writer_result)
            await asyncio.shield(self._writer)

    def _apply_sync(self, item_id, revision, points, claim):
        asyncio.run(self._apply_one(item_id, revision, points, claim=claim))

    async def _apply_one(self, item_id, revision, points, *, claim=None):
        try:
            with self.write_scope() as session:
                self._bound_transaction(session)
                if self.writer_fence is not None and not self.writer_fence(session, claim):
                    return
                rec = self.lifecycle.repo.get(session, item_id)
                if rec is None or rec.native_acceptance_revision != revision:
                    return
                progress = rec.native_entry_progress
                if progress is None:
                    await self.lifecycle.bind_native_spot_sequence(session, item_id, revision=revision, fence=points[-1],
                                                                  paper_analyst=self.paper_analyst)
                    return
                if not isinstance(progress, dict):
                    return
                evidence = recover_after_sequence(item_id, revision, points, progress.get('sequence_fence'),
                                                  self.lifecycle._native_stage_b_point_record)
                if evidence is None:
                    return
                _, stored, window, suffix = evidence
                await self.lifecycle.stage_native_stage_b(session, item_id, revision=revision,
                                                         evidence_item_id=item_id, stored=stored,
                                                         window=window, points=suffix,
                                                         paper_analyst=self.paper_analyst)
                # Persist the per-case acceptance-order proof in the same fenced transaction:
                # the exact fence was re-proven on a later contiguous page and this writer
                # held the gate claim. The /ready indicator reads only these durable markers.
                # Skip the marker if the stage's refresh showed the case no longer matches.
                from capitalguard.infrastructure.db.models import RecommendationStatusEnum as _RSE
                if (rec.status in (_RSE.PENDING, _RSE.ACTIVE)
                        and rec.native_acceptance_revision == revision):
                    updated = dict(rec.native_entry_progress or {})
                    updated['acceptance_order'] = {
                        'revision': revision,
                        'fence_sequence': stored.original.prior.sequence,
                        'verified_through': window.through,
                    }
                    rec.native_entry_progress = updated
        except SQLAlchemyError:
            # A conflicting or unavailable row must not stop another acceptance.
            return
