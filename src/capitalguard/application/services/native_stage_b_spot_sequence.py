"""Sequence evidence for the existing native Spot evaluator, not an execution clock."""
import asyncio
from copy import deepcopy
import logging
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from types import MappingProxyType

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from capitalguard.domain.entities import UserType
from capitalguard.domain.native_spot_paper import PAPER_REVISION_PREFIX, is_native_spot_paper_revision

from capitalguard.application.services.native_stage_b_input import parse_stage_b_trade
from capitalguard.application.services.native_stage_b_spot_trace import (
    _ACTIVATION_STAGED, _ACTIVE, Coverage, Match, Write, note, timed_effect_write_scope,
)
from capitalguard.application.services.native_stage_b_recovery import (
    StageBEligibilityBoundary, StageBPoint, StageBRecoveryWindow, StageBSeries, StageBStoredAcceptance,
    is_native_spot_sequence_fence, recover_stage_b_acceptance,
)


from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

_log = logging.getLogger("uvicorn.error.capitalguard.native_spot")

_SPOT_SERIES = StageBSeries('binance-spot-individual-trade', 'Spot', 'BTCUSDT', 'TRADE', 0)


class _SequenceSnapshot(tuple):
    def __new__(cls, identities, fences, unbound=()):
        snapshot = super().__new__(cls, identities)
        snapshot.fences = MappingProxyType(fences)
        snapshot.unbound = tuple(unbound)
        return snapshot


def spot_point_from_record(point):
    if not isinstance(point, dict) or point.keys() != {'sequence', 'venue_ts_ms', 'venue_ts_us', 'price'}:
        return None
    price = point['price']
    if not isinstance(price, str) or len(price) > 40:
        return None
    try:
        value = StageBPoint(_SPOT_SERIES, point['sequence'], Decimal(price), point['venue_ts_ms'], point['venue_ts_us'])
    except InvalidOperation:
        return None
    return value if is_native_spot_sequence_fence(value, _SPOT_SERIES.symbol) else None


def _snapshot_fence_sequence(revision, marker):
    if (not is_native_spot_paper_revision(revision) or not isinstance(marker, dict)
            or marker.get('revision') != revision):
        return None
    point = spot_point_from_record(marker.get('point'))
    return point.sequence if point is not None else None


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
        note(Coverage.FENCE_ABSENT)
        return None
    record = marker.get('point')
    if not isinstance(record, dict) or type(record.get('sequence')) is not int:
        note(Coverage.FENCE_ABSENT)
        return None
    offset = next((i for i, p in enumerate(points) if p.sequence == record['sequence']), None)
    if offset is None:
        note(Coverage.FENCE_OUTSIDE_PAGE)
        return None
    if offset + 1 >= len(points):
        note(Coverage.FENCE_NO_SUFFIX)
        return None
    fence = points[offset]
    if point_record(fence) != record or not is_native_spot_sequence_fence(fence, fence.series.symbol):
        note(Coverage.FENCE_MISMATCH)
        return None
    suffix = points[offset + 1:]
    stored = StageBStoredAcceptance(revision, None, fence.series, StageBEligibilityBoundary(fence, suffix[0]))
    window = StageBRecoveryWindow(revision, None, fence.series, suffix[-1].sequence)
    if recover_stage_b_acceptance(stored=stored, window=window, points=suffix) is None:
        note(Coverage.PREFIX_UNPROVEN)
        return None
    note(Coverage.RECOVERED)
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
        self.live_acceptance_managed = False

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

    def pending_writer(self):
        """An in-process witness, never a durable proof or claim token."""
        writer = self._writer
        return writer if writer is not None and not writer.done() else None

    def writer_settled(self):
        # The async observing task can time out while the shielded executor still
        # owns a transaction. A cancelled or exceptional future is not a witness.
        writer = self._writer
        return writer is None or (writer.done() and not writer.cancelled() and writer.exception() is None)

    def acceptance_order_verified_any(self):
        """True only for a durable v2 marker with full sequence-path provenance: by-sequence
        origin, fence matching the stored sequence_fence, revision matching the current
        acceptance, AND a committed lifecycle event carrying the same revision and the
        marker's recorded effect sequence (event type must match unless EXIT_BATCH).
        Legacy markers without 'v' never count. Read-side aggregation; never a write."""
        from sqlalchemy import select
        from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent

        progress = Recommendation.native_entry_progress
        marker = progress['acceptance_order']
        effect_kind = marker['effect']['event'].as_string()
        matching_event = select(RecommendationEvent.id).where(
            RecommendationEvent.recommendation_id == Recommendation.id,
            RecommendationEvent.event_data['revision'].as_string() == Recommendation.native_acceptance_revision,
            RecommendationEvent.event_data['sequence'].as_string() == marker['effect']['sequence'].as_string(),
            ((effect_kind == 'EXIT_BATCH') & (RecommendationEvent.event_type == 'FINAL_CLOSE'))
            | ((effect_kind != 'EXIT_BATCH') & (RecommendationEvent.event_type == effect_kind)),
        ).exists()
        with self.read_scope() as session:
            self._bound_transaction(session)
            row = session.execute(
                select(Recommendation.id).where(
                    Recommendation.native_acceptance_revision.startswith(PAPER_REVISION_PREFIX),
                    marker['v'].as_string() == '2',
                    marker['by_sequence'].as_string() == 'true',
                    marker['revision'].as_string() == Recommendation.native_acceptance_revision,
                    marker['fence_sequence'].as_string() == progress['sequence_fence']['point']['sequence'].as_string(),
                    matching_event,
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
            rows = session.execute(select(Recommendation.id, Recommendation.native_acceptance_revision,
                                          Recommendation.native_entry_progress['sequence_fence'],
                                          Recommendation.status, Recommendation.native_entry_progress['spot_entry_cursor'],
                                          Recommendation.native_entry_progress.is_(None))
                .join(User, User.id == Recommendation.analyst_id)
                .where(User.telegram_user_id == self.paper_analyst, User.user_type == UserType.ANALYST,
                       Recommendation.native_acceptance_revision.startswith(PAPER_REVISION_PREFIX), Recommendation.asset == 'BTCUSDT', Recommendation.market == 'Spot',
                       Recommendation.native_order_kind == 'BREAKOUT', Recommendation.is_shadow.is_(False),
                       Recommendation.status.in_((RecommendationStatusEnum.PENDING, RecommendationStatusEnum.ACTIVE)))
                .order_by(Recommendation.id)).tuples().all()
            identities = [(item_id, revision) for item_id, revision, _, _, _, _ in rows]
            fences = {}
            for item_id, revision, marker, status, pending_cursor, _ in rows:
                if status is not RecommendationStatusEnum.PENDING or isinstance(pending_cursor, dict):
                    continue  # cursor validation happens under the case lock
                sequence = _snapshot_fence_sequence(revision, marker)
                if sequence is not None:
                    # Keep the fast negative hint for truly uncovered ranges;
                    # the stored fence is allowed to be exactly one before
                    # the first retained point, even though it is not present.
                    fences[item_id, revision] = sequence
            unbound = [(item_id, revision) for item_id, revision, _, status, _, missing in rows
                       if missing and status is RecommendationStatusEnum.PENDING]
            return _SequenceSnapshot(identities, fences, unbound)

    def bind_acceptance_only(self, committed, point):
        """One immutable, row-locked fence for identities known to be committed.

        Never writes an effect or an acceptance-order marker (an unbound
        case has no marker, and this writes only the sequence fence), so a
        settled bind -- including an applied=False no-op -- can never flip
        the acceptance-order verdict and must not expire its cache. A
        failed or ambiguous commit is retried with the very same
        observation; the row lock prevents replacing a fence.
        """
        ids = committed.unbound if isinstance(committed, _SequenceSnapshot) else committed
        settled = []
        for item_id, revision in ids:
            if self._closing:
                break
            try:
                with self.write_scope() as session:
                    self._bound_transaction(session)
                    applied = asyncio.run(self.lifecycle.bind_native_spot_sequence(
                        session, item_id, revision=revision, fence=point, paper_analyst=self.paper_analyst,
                    ))
                settled.append((item_id, revision))
                if applied:
                    _log.info('native_spot acceptance fence_commit item=%s sequence=%s', item_id, point.sequence)
            except SQLAlchemyError as exc:
                _log_swallowed(_log, 'native_spot:acceptance_bind', exc, level=logging.WARNING)
        return settled

    async def apply(self, committed, points, *, claim=None):
        """True only if a new/changed acceptance-order marker committed.

        That is the sole outcome that can flip the acceptance-order
        verdict, so it is the sole outcome allowed to expire a cached
        False/read-error verdict. Every no-op return (no points, no
        eligible case, writer busy/closing, fence outside the page,
        scope held, fence/cut/cursor-only progress) and every swallowed
        SQLAlchemyError -- staging or commit -- returns False.
        """
        if not points:
            return False
        confirmed_marker = False
        loop = asyncio.get_running_loop()
        # A valid, committed fence cannot change within its revision. If that
        # exact sequence is not in this proven series, the locked writer cannot
        # construct a successor, so don't spend writer time or acquire its lock.
        # A missing/uncertain hint is not authority: keep the existing checks.
        fences = committed.fences if isinstance(committed, _SequenceSnapshot) else {}
        present = {p.sequence for p in points} if fences and all(p.series == _SPOT_SERIES for p in points) else None
        retention_floor = min(present) if present else None
        for item_id, revision in committed:
            if self._closing or (self._writer is not None and not self._writer.done()):
                note(Write.WRITER_BUSY)
                return confirmed_marker
            if (present is not None and (item_id, revision) in fences
                    and fences[item_id, revision] not in present
                    and fences[item_id, revision] + 1 != retention_floor):
                note(Coverage.FENCE_OUTSIDE_PAGE)
                continue
            # One independently committed writer at a time. Timing out the
            # network/probe await does not give another page ownership of it.
            self._writer = loop.run_in_executor(None, self._apply_sync, item_id, revision, points, claim, _ACTIVE.get())
            self._writer.add_done_callback(self._observe_writer_result)
            if await asyncio.shield(self._writer):
                confirmed_marker = True
        return confirmed_marker

    def _apply_sync(self, item_id, revision, points, claim, trace=None):
        token = _ACTIVE.set(trace)
        staged_token = _ACTIVATION_STAGED.set(False)
        try:
            return asyncio.run(self._apply_one(item_id, revision, points, claim=claim))
        finally:
            _ACTIVATION_STAGED.reset(staged_token)
            _ACTIVE.reset(token)

    async def _apply_one(self, item_id, revision, points, *, claim=None):
        """True only after the write scope commits a changed marker.

        The marker is compared before/after staging inside the same
        transaction and the result is claimed only once the scope has
        exited normally: a staged marker whose commit raises, a
        swallowed SQLAlchemyError while staging, and every no-op branch
        (fence/cut/cursor-only writes included -- none of them writes
        the acceptance-order marker) all return False.
        """
        try:
            with timed_effect_write_scope(self.write_scope, item_id) as session:
                self._bound_transaction(session)
                if self.writer_fence is not None and not self.writer_fence(session, claim):
                    note(Write.FENCE_REFUSED)
                    return False
                rec = self.lifecycle.repo.get(session, item_id)
                if rec is None or rec.native_acceptance_revision != revision:
                    note(Match.SCOPE_HELD)
                    return False
                progress = rec.native_entry_progress
                marker_before = deepcopy(progress.get('acceptance_order')) \
                    if isinstance(progress, dict) else None
                bound = activated = False
                if progress is None:
                    if self.live_acceptance_managed:
                        return False  # the single live acceptance lane owns this fence
                    bound = await self.lifecycle.bind_native_spot_sequence(
                        session, item_id, revision=revision, fence=points[-1], paper_analyst=self.paper_analyst)
                else:
                    if not isinstance(progress, dict):
                        note(Match.SCOPE_HELD)
                        return False
                    fence_sequence = _snapshot_fence_sequence(revision, progress.get('sequence_fence'))
                    if 'spot_entry_cursor' in progress:
                        await self.lifecycle.stage_native_spot_entry_suffix(
                            session, item_id, revision=revision, points=points, paper_analyst=self.paper_analyst)
                        if _ACTIVATION_STAGED.get():
                            note(Coverage.CUT_STAGED)  # schedule the adjacent exit evaluation after commit
                        activated = _ACTIVATION_STAGED.get()
                    elif ('spot_exit_cursor' in progress or (rec.status.value == 'ACTIVE'
                            and fence_sequence is not None and all(p.sequence != fence_sequence for p in points))):
                        await self.lifecycle.stage_native_spot_exit_suffix(
                            session, item_id, revision=revision, points=points, paper_analyst=self.paper_analyst)
                        # Fall through: write_scope still owns the durable
                        # commit, and only its normal exit confirms it.
                    else:
                        if (fence_sequence is not None and points[0].sequence == fence_sequence + 1
                                and rec.status.value == 'PENDING'):
                            # The immutable persisted fence can be the exact
                            # predecessor of the whole page, with no new cut.
                            persisted = spot_point_from_record(progress['sequence_fence']['point'])
                            points = (persisted, *points)
                        evidence = recover_after_sequence(item_id, revision, points, progress.get('sequence_fence'),
                                                          self.lifecycle._native_stage_b_point_record)
                        if evidence is None:
                            return False
                        _, stored, window, suffix = evidence
                        await self.lifecycle.stage_native_stage_b(
                            session, item_id, revision=revision, evidence_item_id=item_id, stored=stored,
                            window=window, points=suffix, paper_analyst=self.paper_analyst)
                        activated = _ACTIVATION_STAGED.get()
                # Read the staged progress without a lazy load: after a
                # savepoint rollback the attribute is expired, and forcing
                # a SELECT here could turn a settled no-op into a failed
                # transaction. Marker writes always assign a fresh
                # progress dict, so a changed marker is present here.
                progress_after = getattr(rec, '__dict__', {}).get('native_entry_progress')
                marker_after = progress_after.get('acceptance_order') \
                    if isinstance(progress_after, dict) else None
                marker_staged = marker_after is not None and marker_after != marker_before
            # Only claim a commit after the existing write scope exits normally.
            if bound:
                note(Coverage.FENCE_COMMITTED)
            note(Write.ACTIVATION_COMMIT_CONFIRMED if activated else Write.NO_ACTIVATION_COMMIT)
            return marker_staged
        except SQLAlchemyError:
            # No distinction between an unconfirmed commit and a database error
            # before commit without further transaction evidence.
            note(Write.SQL_UNCONFIRMED)
            return False
