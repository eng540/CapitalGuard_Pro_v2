"""Five progress checkpoints with contiguous bounds (final
architecture audit 2026-12-31, sections 4-5; acceptance section 8.7).

Per (venue, market, symbol) scope, five points, each a contiguous
bound -- the largest N such that every agg_id in [origin, N] is
covered -- with explicit named holes above it.  The largest agg_id
seen is never progress.

    Received >= Persisted >= Evaluated >= Financially committed

as contiguous bounds from one shared origin; an advance that would
break the chain is rejected whole (``ProgressOrderingError``) before
anything mutates.  Evidence complete is usually <= Persisted; for a
recovered decisive interval it may reach the evaluation bound before
evaluation (capture first, section 4.4), so it is hard-bounded by
Received and its relation to Persisted is reported, not forced.

Built on the existing contract, no parallel system: Persisted is the
phase-1 event log + batch chain + tail anchor, Evaluated is the
phase-2 evaluation checkpoint + interval deposits, Financially
committed additionally requires the interval's linked result rows
(transitions, or the evaluated no-transition row) and the caller's
declaration that its outbox intents committed in the same
transaction.  Received adds the durable intake receipt the audit
found missing; Evidence complete adds the section-5.2 manifest.

Verify-before-use: persisted coverage is folded in only over a
chain segment and tail anchor that verify (or a segment the caller
has just verified inside this same transaction, named as such);
a tampered/deleted/unanchored tail blocks the advance named, and
the boot resumer refuses to consume anything over it.

Transaction ownership matches the checkpoint store: this service
only flushes; the caller commits progress with the work it records,
so a crash keeps both or neither -- kill at any boundary between
the five points resumes from the last committed bound with no
skip, no repeat and no lost committed work.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum

from sqlalchemy import and_, func, insert, select
from sqlalchemy.orm import Session

from capitalguard.application.services.evaluation_checkpoint import (
    CheckpointKey, _row_event, _row_interval)
from capitalguard.domain.market_event import batch_fingerprint
from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
    EvaluationCheckpoint, EvaluationIntervalDeposit, EvaluationResult)
from capitalguard.infrastructure.db.models.event_log import (
    MarketEventBatchHead, MarketEventLog)
from capitalguard.infrastructure.db.models.progress_checkpoint import (
    EvidenceManifest, MarketEventReceipt, PathProgressCheckpoint)


def _cooperative_yield(counter: int) -> None:
    """Boot verification runs in a thread beside the API loop on a
    small CPU quota: a pure-Python fingerprint scan can starve
    /live until the platform restarts the container, so the scan
    periodically sleeps briefly and lets liveness answer.  This
    changes scheduling only -- every row still verifies before
    any bound is consumed (fail-closed unchanged)."""
    if counter and counter % 1000 == 0:
        time.sleep(0.005)


class ProgressPoint(Enum):
    RECEIVED = "received"
    PERSISTED = "persisted"
    EVALUATED = "evaluated"
    FINANCIALLY_COMMITTED = "financially_committed"
    EVIDENCE_COMPLETE = "evidence_complete"


# Hard ordering chain (section 5.1).  Evidence complete is bounded
# by Received and reported against Persisted, per capture-first.
_CHAIN = (ProgressPoint.RECEIVED, ProgressPoint.PERSISTED,
          ProgressPoint.EVALUATED, ProgressPoint.FINANCIALLY_COMMITTED)


class ProgressOrderingError(ValueError):
    """An advance would break Received >= Persisted >= Evaluated >=
    Financially committed (or Evidence <= Received).  Raised before
    any mutation so the caller's transaction rejects whole."""


class ProgressConflictError(ValueError):
    """Same identity, different content (receipt/manifest): named,
    never silently chosen."""


@dataclass(frozen=True)
class Hole:
    start: int
    end: int
    reason: str


@dataclass(frozen=True)
class PointState:
    point: ProgressPoint
    origin_agg_id: int | None
    contiguous_bound: int | None
    max_seen_agg_id: int | None
    coverage: tuple
    holes: tuple


@dataclass(frozen=True)
class ProgressSnapshot:
    key: CheckpointKey
    points: dict
    violations: tuple

    def bound(self, point: ProgressPoint):
        state = self.points.get(point)
        return None if state is None else state.contiguous_bound


@dataclass(frozen=True)
class ReceiptInput:
    first_agg_id: int
    agg_id: int
    fingerprint: str
    source: str
    receive_time_ms: int


def merge_intervals(intervals) -> list:
    merged: list = []
    for start, end in sorted(intervals):
        if end < start:
            raise ValueError(f"invalid_interval:{start}-{end}")
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def contiguous_state(origin, coverage, *, hole_reason: str):
    """(bound, holes, max_seen) for coverage from one origin.

    The bound extends only over unbroken coverage from the origin;
    every uncovered interval between the bound and the largest
    covered id is a named hole.  Coverage below the origin is
    clipped (a late refill under an established origin is recorded
    in its source table and named by the existing late-refill
    blocker, it does not move the origin)."""
    if origin is None:
        return None, (), None
    if not coverage:
        # Known origin, no coverage (e.g. Evidence complete
        # regressed after a missing-object incident): bound is
        # origin-1 explicitly, not unknown.
        return origin - 1, (), None
    clipped = [(max(start, origin), end) for start, end in coverage
               if end >= origin]
    if not clipped:
        return origin - 1, (), None
    merged = merge_intervals(clipped)
    max_seen = merged[-1][1]
    holes = []
    cursor = origin
    for start, end in merged:
        if start > cursor:
            holes.append(Hole(cursor, start - 1, hole_reason))
        cursor = max(cursor, end + 1)
    # The bound stops at the first hole; coverage above it is seen,
    # named, and never counted as progress.
    bound = (holes[0].start - 1) if holes else merged[-1][1]
    return bound, tuple(holes), max_seen


def _point_fingerprint(key: CheckpointKey, point: ProgressPoint,
                       origin, bound, coverage) -> str:
    canonical = "|".join([
        "path_progress", key.venue, key.market, key.symbol, point.value,
        str(origin), str(bound),
        ",".join(f"{s}-{e}" for s, e in coverage)])
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True)
class VerifiedChainContext:
    """One boot verification result reused by every later stage.

    ``through_batch_seq`` is the anchored tail verified in this
    transaction (batches at/below ``trusted_through_batch_seq`` were
    verified before that horizon was recorded and are bound to it
    by head fingerprint; batches after it were verified row by row
    here).  Later stages consume this context instead of reloading
    heads, rechecking the anchor, or reverifying history."""
    key: CheckpointKey
    through_batch_seq: int | None
    tail_head_fingerprint: str | None
    trusted_through_batch_seq: int | None
    problems: tuple
    verified_event_total: int | None = None


def _verified_fingerprint(key, row, verified_seq, verified_head_fp,
                          verified_event_total=None):
    coverage = _coverage_of(row)
    canonical = "|".join([
        "path_progress_verified", key.venue, key.market, key.symbol,
        str(row.origin_agg_id), str(row.contiguous_bound),
        ",".join(f"{a}-{b}" for a, b in coverage),
        str(verified_seq), str(verified_head_fp),
        str(verified_event_total)])
    return hashlib.sha256(canonical.encode()).hexdigest()


def _coverage_of(row: PathProgressCheckpoint) -> list:
    try:
        raw = json.loads(row.coverage_json or "[]")
        return merge_intervals([(int(s), int(e)) for s, e in raw])
    except (ValueError, TypeError):
        return []


class ProgressCheckpointStore:
    """Five-point progress reads/writes against a caller session."""

    # -- rows / origin ------------------------------------------------
    def _rows(self, session: Session, key: CheckpointKey) -> dict:
        rows = session.execute(
            select(PathProgressCheckpoint).where(
                PathProgressCheckpoint.venue == key.venue,
                PathProgressCheckpoint.market == key.market,
                PathProgressCheckpoint.symbol == key.symbol)).scalars().all()
        return {ProgressPoint(row.point): row for row in rows
                if row.point in {p.value for p in ProgressPoint}}

    def _origin(self, session: Session, key: CheckpointKey,
                candidate_start=None, explicit=None):
        rows = self._rows(session, key)
        for row in rows.values():
            if row.origin_agg_id is not None:
                return row.origin_agg_id
        if explicit is not None:
            return explicit
        starts = []
        if candidate_start is not None:
            starts.append(candidate_start)
        # A scope with pre-progress history (legacy log / deposits)
        # origins at its earliest recorded id, not at the first
        # interval this service happens to fold in -- otherwise
        # already-evaluated ids below a later origin would be
        # clipped out of the ordering relations.
        log_min = session.execute(
            select(func.min(MarketEventBatchHead.id_min)).where(
                MarketEventBatchHead.venue == key.venue,
                MarketEventBatchHead.market == key.market,
                MarketEventBatchHead.symbol == key.symbol)).scalar()
        if log_min is not None:
            starts.append(int(log_min))
        deposit_min = session.execute(
            select(func.min(
                EvaluationIntervalDeposit.interval_start_agg_id)).where(
                EvaluationIntervalDeposit.venue == key.venue,
                EvaluationIntervalDeposit.market == key.market,
                EvaluationIntervalDeposit.symbol == key.symbol)).scalar()
        if deposit_min is not None:
            starts.append(int(deposit_min))
        return min(starts) if starts else None

    def _state(self, row, point: ProgressPoint) -> PointState:
        if row is None:
            return PointState(point, None, None, None, (), ())
        coverage = _coverage_of(row)
        bound, holes, max_seen = contiguous_state(
            row.origin_agg_id, coverage,
            hole_reason=f"{point.value}_gap")
        return PointState(point, row.origin_agg_id, bound, max_seen,
                          tuple(coverage), holes)

    def snapshot(self, session: Session, key: CheckpointKey
                 ) -> ProgressSnapshot:
        key = key.normalized()
        rows = self._rows(session, key)
        points = {point: self._state(rows.get(point), point)
                  for point in ProgressPoint}
        violations = list(self._ordering_violations(points))
        origins = {row.origin_agg_id for row in rows.values()
                   if row.origin_agg_id is not None}
        if len(origins) > 1:
            violations.append(
                "progress_origin_mismatch:"
                + ",".join(str(o) for o in sorted(origins)))
        for point, row in rows.items():
            state = points[point]
            if row.fingerprint and row.fingerprint != _point_fingerprint(
                    key, point, state.origin_agg_id,
                    state.contiguous_bound, state.coverage):
                violations.append(f"progress_row_tampered:{point.value}")
            if row.contiguous_bound != state.contiguous_bound:
                violations.append(
                    f"progress_bound_mismatch:{point.value}")
            if point is ProgressPoint.PERSISTED and (
                    row.verified_batch_seq is not None
                    or row.verified_event_total is not None
                    or row.verified_head_fingerprint is not None
                    or row.verified_fingerprint is not None):
                if not row.verified_batch_seq \
                        or row.verified_event_total is None \
                        or not row.verified_head_fingerprint \
                        or row.verified_fingerprint != \
                        _verified_fingerprint(
                            key, row, row.verified_batch_seq,
                            row.verified_head_fingerprint,
                            row.verified_event_total):
                    violations.append("verified_horizon_tampered")
        # Evaluated progress must agree with the authoritative
        # evaluation marker; disagreement is named, never averaged.
        marker = session.execute(
            select(EvaluationCheckpoint).where(
                EvaluationCheckpoint.venue == key.venue,
                EvaluationCheckpoint.market == key.market,
                EvaluationCheckpoint.symbol == key.symbol)
        ).scalar_one_or_none()
        evaluated = points[ProgressPoint.EVALUATED].contiguous_bound
        if marker is not None and marker.last_evaluated_agg_id is not None:
            if evaluated is None:
                violations.append("evaluated_progress_missing_for_marker")
            elif evaluated != marker.last_evaluated_agg_id:
                violations.append(
                    "evaluated_bound_marker_mismatch:"
                    f"{evaluated}!={marker.last_evaluated_agg_id}")
        return ProgressSnapshot(key, points, tuple(violations))

    @staticmethod
    def _ordering_excess(points: dict) -> dict:
        """{(later, earlier): excess} for every ordering relation
        currently broken, excess = how far the later bound stands
        past the earlier one.  A missing earlier point counts from
        the shared origin (bound origin-1), so a healing advance
        that first creates the earlier point registers as a smaller
        excess, never a new violation."""
        bounds = {p: points[p].contiguous_bound for p in ProgressPoint}
        excess = {}
        # Adjacent relations plus the transitive ones over Received
        # (and Financially over Persisted): with only adjacents, a
        # pre-existing persisted>received let Evaluated climb to
        # Persisted -- past the broken Received horizon -- without
        # increasing any measured excess (reviewer 20854, R=10,
        # P=20, E=10 -> 20).  Healing advances of Received or
        # Persisted only ever shrink these excesses, so partial
        # catch-up stays allowed exactly as before.
        pairs = list(zip(_CHAIN, _CHAIN[1:])) + [
            (ProgressPoint.RECEIVED,
             ProgressPoint.EVALUATED),
            (ProgressPoint.RECEIVED,
             ProgressPoint.FINANCIALLY_COMMITTED),
            (ProgressPoint.PERSISTED,
             ProgressPoint.FINANCIALLY_COMMITTED),
            (ProgressPoint.RECEIVED,
             ProgressPoint.EVIDENCE_COMPLETE)]
        for earlier, later in pairs:
            if bounds[later] is None:
                continue
            if bounds[earlier] is not None:
                if bounds[later] > bounds[earlier]:
                    excess[(later, earlier)] = (
                        bounds[later] - bounds[earlier])
            else:
                origin = (points[earlier].origin_agg_id
                          or points[later].origin_agg_id)
                floor = origin - 1 if origin is not None else 0
                excess[(later, earlier)] = bounds[later] - floor
        return excess

    @staticmethod
    def _ordering_violations(points: dict) -> list:
        violations = []
        bounds = {p: points[p].contiguous_bound for p in ProgressPoint}
        for earlier, later in zip(_CHAIN, _CHAIN[1:]):
            if bounds[earlier] is not None and bounds[later] is not None \
                    and bounds[later] > bounds[earlier]:
                violations.append(
                    f"ordering:{later.value}>{earlier.value}:"
                    f"{bounds[later]}>{bounds[earlier]}")
            if bounds[earlier] is None and bounds[later] is not None:
                violations.append(
                    f"ordering:{later.value}_without_{earlier.value}")
        evidence = bounds[ProgressPoint.EVIDENCE_COMPLETE]
        received = bounds[ProgressPoint.RECEIVED]
        if evidence is not None and received is None:
            violations.append("ordering:evidence_complete_without_received")
        elif evidence is not None and received is not None \
                and evidence > received:
            violations.append(
                f"ordering:evidence_complete>received:{evidence}>{received}")
        return violations

    # -- coverage application (ordering checked before mutation) ------
    def _apply(self, session: Session, key: CheckpointKey,
               point: ProgressPoint, intervals, *, generation=None,
               origin_explicit=None, replace_coverage=False,
               last_batch_seq=None) -> PointState:
        key = key.normalized()
        intervals = [(int(s), int(e)) for s, e in intervals]
        rows = self._rows(session, key)
        candidate = min((s for s, _ in intervals), default=None)
        origin = self._origin(session, key, candidate_start=candidate,
                              explicit=origin_explicit)
        if origin is None:
            raise ProgressOrderingError(
                f"progress_origin_unknown:{point.value}")
        existing = _coverage_of(rows[point]) if point in rows else []
        coverage = merge_intervals(
            intervals if replace_coverage else existing + intervals)
        bound, holes, max_seen = contiguous_state(
            origin, coverage, hole_reason=f"{point.value}_gap")
        # Tentative ordering over every point before mutating any.
        points = {p: self._state(rows.get(p), p) for p in ProgressPoint}
        points[point] = PointState(point, origin, bound, max_seen,
                                   tuple(coverage), holes)
        # Points created earlier under this origin keep it; a point
        # with no row yet has no bound and cannot violate by absence
        # unless a later point advances past it (checked above).
        violations = self._ordering_violations(points)
        if violations:
            # Reject only violations this advance creates or
            # worsens.  A pre-existing violation (live 2027-01-02:
            # persisted>received in 29 scopes) must not reject the
            # partial healing advances that close it --
            # reconcile_legacy_receipts reconstructs receipts in
            # chunks, and rejecting every chunk that still lags
            # Persisted rolled the whole healing back at every
            # boot, permanently.  Thresholds are unchanged: an
            # advance that breaks a relation, or widens a broken
            # one, still rejects whole before any mutation.
            before_points = {p: self._state(rows.get(p), p)
                             for p in ProgressPoint}
            before = self._ordering_excess(before_points)
            after = self._ordering_excess(points)
            worsened = [relation for relation, excess
                        in after.items()
                        if excess > before.get(relation, 0)]
            if worsened:
                raise ProgressOrderingError(";".join(violations))
        row = rows.get(point)
        if row is None:
            row = PathProgressCheckpoint(
                venue=key.venue, market=key.market, symbol=key.symbol,
                point=point.value)
            session.add(row)
        row.origin_agg_id = origin
        row.contiguous_bound = bound
        row.max_seen_agg_id = max_seen
        row.coverage_json = json.dumps([list(i) for i in coverage])
        row.holes_json = json.dumps([
            {"start": h.start, "end": h.end, "reason": h.reason}
            for h in holes])
        row.fingerprint = _point_fingerprint(
            key, point, origin, bound, coverage)
        if generation is not None:
            row.generation = generation
        if last_batch_seq is not None:
            row.last_batch_seq = last_batch_seq
        if point is ProgressPoint.PERSISTED \
                and row.verified_batch_seq is not None \
                and row.verified_head_fingerprint:
            # Coverage legitimately advanced by this code path; the
            # verified horizon itself is unchanged, so rebind it to
            # the new coverage/bound in the same transaction.
            row.verified_fingerprint = _verified_fingerprint(
                key, row, row.verified_batch_seq,
                row.verified_head_fingerprint,
                row.verified_event_total)
        row.updated_at = datetime.now(timezone.utc)
        session.flush()
        return points[point]

    # -- Received ------------------------------------------------------
    def record_received(self, session: Session, key: CheckpointKey,
                        receipts, *, origin_explicit=None,
                        generation=None) -> PointState:
        """Durable intake receipts before processing.  Idempotent per
        agg_id; same id with a different fingerprint is a conflict.
        One bounded lookup for the whole call, never one query per
        receipt on the live writer path."""
        key = key.normalized()
        receipts = list(receipts)
        by_agg_id: dict = {}
        for receipt in receipts:
            if receipt.agg_id < receipt.first_agg_id:
                raise ValueError(
                    "invalid_receipt_interval:"
                    f"{receipt.first_agg_id}-{receipt.agg_id}")
            prior = by_agg_id.get(receipt.agg_id)
            if prior is not None and prior.fingerprint != receipt.fingerprint:
                raise ProgressConflictError(
                    f"receipt_conflict:{key.symbol}:{receipt.agg_id}")
            by_agg_id.setdefault(receipt.agg_id, receipt)
        existing = {}
        if by_agg_id:
            existing = {row.agg_id: row for row in session.execute(
                select(MarketEventReceipt).where(
                    MarketEventReceipt.venue == key.venue,
                    MarketEventReceipt.market == key.market,
                    MarketEventReceipt.symbol == key.symbol,
                    MarketEventReceipt.agg_id.in_(list(by_agg_id)))
            ).scalars()}
        new_rows = []
        for agg_id, receipt in by_agg_id.items():
            row = existing.get(agg_id)
            if row is not None:
                if row.fingerprint != receipt.fingerprint:
                    raise ProgressConflictError(
                        f"receipt_conflict:{key.symbol}:{agg_id}")
            else:
                new_rows.append({
                    "venue": key.venue, "market": key.market,
                    "symbol": key.symbol, "agg_id": receipt.agg_id,
                    "first_agg_id": receipt.first_agg_id,
                    "fingerprint": receipt.fingerprint,
                    "source": receipt.source,
                    "receive_time_ms": receipt.receive_time_ms})
        if new_rows:
            # One executemany insert for the whole flush, not one ORM
            # unit-of-work row per aggTrade event: receipts land beside
            # every shadow-log event, so per-row overhead is paid at
            # full feed rate on the writer thread (2027-01-01).
            session.execute(insert(MarketEventReceipt), new_rows)
        session.flush()
        return self._apply(
            session, key, ProgressPoint.RECEIVED,
            [(r.first_agg_id, r.agg_id) for r in receipts],
            origin_explicit=origin_explicit, generation=generation)

    def _missing_receipt_log_rows(self, session, key, *,
                                  through_batch_seq=None,
                                  after_agg_id=None):
        """Log rows with no receipt yet (outer join on the unique
        receipt key), optionally only up to one batch.  This is the
        legacy-repair set; scopes whose receipts are complete return
        empty without scanning receipt history into Python."""
        stmt = select(
            MarketEventLog.agg_id, MarketEventLog.window_n,
            MarketEventLog.fingerprint,
            MarketEventLog.receive_time_ms).outerjoin(
            MarketEventReceipt, and_(
                MarketEventReceipt.venue == MarketEventLog.venue,
                MarketEventReceipt.market == MarketEventLog.market,
                MarketEventReceipt.symbol == MarketEventLog.symbol,
                MarketEventReceipt.agg_id == MarketEventLog.agg_id)
        ).where(
            MarketEventLog.venue == key.venue,
            MarketEventLog.market == key.market,
            MarketEventLog.symbol == key.symbol,
            MarketEventReceipt.id.is_(None))
        if through_batch_seq is not None:
            stmt = stmt.where(
                MarketEventLog.batch_seq <= through_batch_seq)
        if after_agg_id is not None:
            # Settled received coverage needs no anti-join rescan:
            # only ids past the contiguous bound can be missing.
            stmt = stmt.where(MarketEventLog.agg_id > after_agg_id)
        return session.execute(
            stmt.order_by(MarketEventLog.agg_id)
            .execution_options(stream_results=True, yield_per=1000))

    @staticmethod
    def _legacy_receipt(row) -> ReceiptInput:
        window = row.window_n if type(row.window_n) is int \
            and row.window_n > 1 else 1
        return ReceiptInput(
            first_agg_id=row.agg_id - window + 1, agg_id=row.agg_id,
            fingerprint=row.fingerprint,
            source="legacy_log_reconcile",
            receive_time_ms=row.receive_time_ms)

    def reconcile_legacy_receipts(self, session: Session,
                                  key: CheckpointKey, *,
                                  through_batch_seq=None,
                                  generation=None) -> int:
        """Boot reconciliation for scopes persisted before receipts
        existed: reconstruct each missing receipt from the log row's
        own receive time, named ``legacy_log_reconcile``.  Returns
        how many receipts were reconstructed; coverage then covers
        exactly what the log proves was received.  With
        ``through_batch_seq`` only batches up to it reconcile (the
        live advance path repairing a pre-progress scope in its own
        transaction, once, instead of failing ordering forever)."""
        key = key.normalized()
        rows = self._rows(session, key)
        received_row = rows.get(ProgressPoint.RECEIVED)
        after = received_row.contiguous_bound \
            if received_row is not None else None
        if after is not None:
            # Received bound already covers every persisted head:
            # no anti-join over the event log at all.
            head_stmt = select(func.max(
                MarketEventBatchHead.id_max)).where(
                MarketEventBatchHead.venue == key.venue,
                MarketEventBatchHead.market == key.market,
                MarketEventBatchHead.symbol == key.symbol)
            if through_batch_seq is not None:
                head_stmt = head_stmt.where(
                    MarketEventBatchHead.batch_seq
                    <= through_batch_seq)
            max_id = session.execute(head_stmt).scalar()
            if max_id is None or after >= max_id:
                return 0
        if received_row is None:
            # Fold existing receipts streamed/merged (memory follows
            # holes), bounded to the named batch horizon.
            stmt = select(
                MarketEventReceipt.first_agg_id,
                MarketEventReceipt.agg_id).where(
                MarketEventReceipt.venue == key.venue,
                MarketEventReceipt.market == key.market,
                MarketEventReceipt.symbol == key.symbol)
            if through_batch_seq is not None:
                horizon = session.execute(
                    select(func.max(MarketEventBatchHead.id_max)).where(
                        MarketEventBatchHead.venue == key.venue,
                        MarketEventBatchHead.market == key.market,
                        MarketEventBatchHead.symbol == key.symbol,
                        MarketEventBatchHead.batch_seq
                        <= through_batch_seq)).scalar()
                if horizon is not None:
                    stmt = stmt.where(
                        MarketEventReceipt.first_agg_id <= horizon)
            intervals = []
            for first, agg in session.execute(
                    stmt.order_by(MarketEventReceipt.first_agg_id)
                    .execution_options(stream_results=True,
                                       yield_per=1000)):
                first, agg = int(first), int(agg)
                if intervals and first <= intervals[-1][1] + 1:
                    intervals[-1] = (intervals[-1][0],
                                     max(intervals[-1][1], agg))
                else:
                    intervals.append((first, agg))
            if intervals:
                self._apply(session, key, ProgressPoint.RECEIVED,
                            intervals, generation=generation)
        # Missing receipts in bounded chunks; each chunk records
        # idempotently, so an ambiguous commit retry observes the
        # landed receipts instead of duplicating them.
        total = 0
        chunk = []
        for row in self._missing_receipt_log_rows(
                session, key, through_batch_seq=through_batch_seq,
                after_agg_id=after):
            chunk.append(self._legacy_receipt(row))
            if len(chunk) >= 1000:
                self.record_received(session, key, chunk,
                                     generation=generation)
                total += len(chunk)
                chunk = []
        if chunk:
            self.record_received(session, key, chunk,
                                 generation=generation)
            total += len(chunk)
        return total

    def _insert_receipts(self, session, key, receipts) -> None:
        for receipt in receipts:
            session.add(MarketEventReceipt(
                venue=key.venue, market=key.market, symbol=key.symbol,
                agg_id=receipt.agg_id,
                first_agg_id=receipt.first_agg_id,
                fingerprint=receipt.fingerprint,
                source=receipt.source,
                receive_time_ms=receipt.receive_time_ms))
        session.flush()

    def ensure_receipts_for_batch(self, session: Session,
                                  key: CheckpointKey, *,
                                  batch_seq: int) -> PointState | None:
        """Receipts for one verified batch's rows, reconstructing
        named legacy receipts where intake predates receipts.  Used
        inside the checkpoint advance transaction so Received never
        lags an interval being marked Evaluated.  The existing-
        receipt lookup is bounded to this batch's agg_ids."""
        key = key.normalized()
        rows = session.execute(
            select(MarketEventLog).where(
                MarketEventLog.venue == key.venue,
                MarketEventLog.market == key.market,
                MarketEventLog.symbol == key.symbol,
                MarketEventLog.batch_seq == batch_seq)).scalars().all()
        if not rows:
            return None
        have = {agg_id for agg_id in session.execute(
            select(MarketEventReceipt.agg_id).where(
                MarketEventReceipt.venue == key.venue,
                MarketEventReceipt.market == key.market,
                MarketEventReceipt.symbol == key.symbol,
                MarketEventReceipt.agg_id.in_(
                    [row.agg_id for row in rows]))).scalars()}
        receipts = []
        for row in rows:
            if row.agg_id in have:
                window = row.window_n if type(row.window_n) is int \
                    and row.window_n > 1 else 1
                receipts.append(ReceiptInput(
                    first_agg_id=row.agg_id - window + 1,
                    agg_id=row.agg_id, fingerprint=row.fingerprint,
                    source=row.sources.split("+")[0],
                    receive_time_ms=row.receive_time_ms))
            else:
                receipts.append(self._legacy_receipt(row))
        return self.record_received(session, key, receipts)

    def ensure_receipts_for_advance(self, session: Session,
                                    key: CheckpointKey, *,
                                    batch_seq: int, start: int,
                                    end: int) -> None:
        """Received coverage must reach ``end`` before Persisted /
        Evaluated fold the same interval, or ordering rejects the
        whole advance.  A scope evaluated before progress rows
        existed has a marker beyond its received coverage: repair
        its legacy receipts up to this batch in this transaction
        (named ``legacy_log_reconcile``) instead of erroring every
        live flush.  The contiguous fast path touches one batch."""
        key = key.normalized()
        rows = self._rows(session, key)
        received = self._state(rows.get(ProgressPoint.RECEIVED),
                               ProgressPoint.RECEIVED)
        bound = received.contiguous_bound
        if bound is not None and bound >= end:
            return
        if bound is not None and bound >= start - 1:
            self.ensure_receipts_for_batch(
                session, key, batch_seq=batch_seq)
            return
        self.reconcile_legacy_receipts(
            session, key, through_batch_seq=batch_seq)

    # -- Persisted ------------------------------------------------------
    def _trusted_horizon(self, session, key):
        """(seq, head_fp, problems): the recorded verified horizon,
        trusted only when its binding fingerprint recomputes, the
        progress row itself recomputes, and the head at that seq
        still carries the recorded fingerprint.  Anything else is
        named and nothing is trusted."""
        row = self._rows(session, key).get(ProgressPoint.PERSISTED)
        if row is None or row.verified_batch_seq is None:
            return None, None, None, ()
        seq, head_fp = row.verified_batch_seq, \
            row.verified_head_fingerprint
        total = row.verified_event_total
        state = self._state(row, ProgressPoint.PERSISTED)
        if not seq or total is None or not head_fp \
                or row.verified_fingerprint != \
                _verified_fingerprint(key, row, seq, head_fp, total) \
                or (row.fingerprint and row.fingerprint !=
                    _point_fingerprint(
                        key, ProgressPoint.PERSISTED,
                        state.origin_agg_id, state.contiguous_bound,
                        state.coverage)):
            return None, None, None, ("verified_horizon_tampered",)
        head = session.execute(
            select(MarketEventBatchHead.fingerprint).where(
                MarketEventBatchHead.venue == key.venue,
                MarketEventBatchHead.market == key.market,
                MarketEventBatchHead.symbol == key.symbol,
                MarketEventBatchHead.batch_seq == seq)).scalar()
        if head != head_fp:
            return None, None, None, (f"verified_horizon_head_mismatch:{seq}",)
        return seq, head_fp, total, ()

    def _record_verified_horizon(self, session, key, seq, head_fp,
                                 event_total=None):
        if seq is None or not head_fp:
            return
        row = self._rows(session, key).get(ProgressPoint.PERSISTED)
        if row is None:
            return
        if row.verified_batch_seq is not None \
                and row.verified_batch_seq > seq:
            return  # never regress a further verified horizon
        if event_total is None:
            return
        row.verified_batch_seq = seq
        row.verified_event_total = event_total
        row.verified_head_fingerprint = head_fp
        row.verified_fingerprint = _verified_fingerprint(
            key, row, seq, head_fp, event_total)
        session.flush()

    def verify_chain_context(self, session: Session,
                             key: CheckpointKey, *,
                             page_size: int = 250
                             ) -> VerifiedChainContext:
        """Verify-before-use, bounded and incremental.

        Batches at/below the recorded trusted horizon were verified
        row by row before that horizon was recorded and are bound
        to it by head fingerprint + anchor; only batches after it
        verify here, heads in cursor pages of ``page_size`` and
        events streamed column-only grouped by batch.  No stage
        loads every head or scope, and the returned context is the
        single verification later boot stages reuse.  A missing or
        tampered horizon verifies in full once (or blocks named
        when tampered) -- unprocessed/unproven batches are never
        bypassed.

        The verification is bounded to the tail captured first:
        heads and the event-row stream both stop at that
        batch_seq.  The reads below are separate statements with
        no shared snapshot and the event-log writer is not fenced
        by the boot lease, so a batch committed by a live writer
        while verification runs would otherwise appear in a later
        heads page with no rows in the earlier row stream and be
        named a false ``count_mismatch`` -- fatal, holding the
        whole boot.  A batch past the captured tail is outside
        this verification (nothing is consumed past the verified
        bound; the live path / next boot verifies it), while a
        real count mismatch at or below the tail stays fatal
        named exactly as before."""
        key = key.normalized()
        from capitalguard.application.services.event_log_shadow import (
            tail_anchor_problems_bounded)
        tail = session.execute(
            select(MarketEventBatchHead.batch_seq,
                   MarketEventBatchHead.fingerprint).where(
                MarketEventBatchHead.venue == key.venue,
                MarketEventBatchHead.market == key.market,
                MarketEventBatchHead.symbol == key.symbol)
            .order_by(MarketEventBatchHead.batch_seq.desc())
            .limit(1)).first()
        trusted_seq, trusted_fp, trusted_total, horizon_problems = \
            self._trusted_horizon(session, key)
        problems, _anchored = tail_anchor_problems_bounded(
            session, key.scope,
            trusted_through_batch_seq=trusted_seq,
            trusted_event_total=trusted_total)
        problems = list(problems)
        problems.extend(horizon_problems)
        if tail is None:
            return VerifiedChainContext(
                key, None, None, None, tuple(problems))
        if horizon_problems:
            return VerifiedChainContext(
                key, tail.batch_seq, tail.fingerprint, None,
                tuple(problems))
        if trusted_seq is not None and trusted_seq > tail.batch_seq:
            problems.append(
                f"verified_horizon_beyond_tail:{trusted_seq}")
            return VerifiedChainContext(
                key, tail.batch_seq, tail.fingerprint, None,
                tuple(problems))
        if trusted_seq == tail.batch_seq:
            return VerifiedChainContext(
                key, tail.batch_seq, tail.fingerprint, trusted_seq,
                tuple(problems), verified_event_total=trusted_total)
        from capitalguard.domain.market_event import MarketEvent
        event_stmt = select(
            MarketEventLog.batch_seq, MarketEventLog.agg_id,
            MarketEventLog.price, MarketEventLog.qty,
            MarketEventLog.event_time_ms,
            MarketEventLog.receive_time_ms,
            MarketEventLog.sequence_state,
            MarketEventLog.window_n, MarketEventLog.low,
            MarketEventLog.high, MarketEventLog.event_time_end_ms,
            MarketEventLog.legs_json, MarketEventLog.fingerprint).where(
            MarketEventLog.venue == key.venue,
            MarketEventLog.market == key.market,
            MarketEventLog.symbol == key.symbol,
            MarketEventLog.batch_seq <= tail.batch_seq)
        if trusted_seq is not None:
            event_stmt = event_stmt.where(
                MarketEventLog.batch_seq > trusted_seq)
        row_stream = iter(session.execute(
            event_stmt.order_by(MarketEventLog.batch_seq,
                                MarketEventLog.position)
            .execution_options(stream_results=True, yield_per=1000)))
        pending = next(row_stream, None)
        seen_rows = 0
        verified_total = trusted_total or 0
        prev_fp = trusted_fp or ""
        expected_seq = trusted_seq + 1 if trusted_seq else None
        cursor = trusted_seq or 0
        page_size = max(1, int(page_size))
        while True:
            heads = session.execute(
                select(MarketEventBatchHead).where(
                    MarketEventBatchHead.venue == key.venue,
                    MarketEventBatchHead.market == key.market,
                    MarketEventBatchHead.symbol == key.symbol,
                    MarketEventBatchHead.batch_seq > cursor,
                    MarketEventBatchHead.batch_seq <= tail.batch_seq)
                .order_by(MarketEventBatchHead.batch_seq)
                .limit(page_size)).scalars().all()
            if not heads:
                break
            for head in heads:
                cursor = head.batch_seq
                verified_total += head.event_count
                if expected_seq is not None \
                        and head.batch_seq != expected_seq:
                    problems.append(f"missing_batch_seq:{expected_seq}")
                expected_seq = head.batch_seq + 1
                if head.prev_fingerprint != prev_fp:
                    problems.append(
                        f"prev_link_broken:{head.batch_seq}")
                prev_fp = head.fingerprint
                while pending is not None \
                        and pending.batch_seq < head.batch_seq:
                    pending = next(row_stream, None)
                rows = []
                while pending is not None \
                        and pending.batch_seq == head.batch_seq:
                    rows.append(pending)
                    seen_rows += 1
                    _cooperative_yield(seen_rows)
                    pending = next(row_stream, None)
                if len(rows) != head.event_count:
                    problems.append(f"count_mismatch:{head.batch_seq}")
                    continue
                for row in rows:
                    event = MarketEvent(
                        venue=key.venue, market=key.market,
                        symbol=key.symbol, agg_id=row.agg_id,
                        price=row.price, qty=row.qty,
                        event_time_ms=row.event_time_ms,
                        receive_time_ms=row.receive_time_ms,
                        source="live",
                        sequence_state=row.sequence_state,
                        window_n=row.window_n, low=row.low,
                        high=row.high,
                        event_time_end_ms=row.event_time_end_ms,
                        legs_json=row.legs_json)
                    if event.fingerprint() != row.fingerprint:
                        problems.append(
                            f"event_tampered:{head.batch_seq}:"
                            f"{row.agg_id}")
                    window = row.window_n if type(row.window_n) is int \
                        and row.window_n > 1 else 1
                    row_start = row.agg_id - window + 1
                    if row_start < head.id_min \
                            or row.agg_id > head.id_max:
                        problems.append(
                            f"row_outside_head_range:"
                            f"{head.batch_seq}:{row.agg_id}")
                if batch_fingerprint(
                        scope=key.scope, batch_seq=head.batch_seq,
                        id_min=head.id_min, id_max=head.id_max,
                        event_fingerprints=[r.fingerprint for r in rows],
                        prev_fingerprint=head.prev_fingerprint) \
                        != head.fingerprint:
                    problems.append(f"batch_tampered:{head.batch_seq}")
                if len(problems) > 100:
                    problems = problems[:100] + ["chain_problems:+more"]
                    return VerifiedChainContext(
                        key, tail.batch_seq, tail.fingerprint,
                        trusted_seq, tuple(problems),
                        verified_event_total=verified_total)
            if len(heads) < page_size:
                break
        return VerifiedChainContext(
            key, tail.batch_seq, tail.fingerprint, trusted_seq,
            tuple(problems), verified_event_total=verified_total)

    def verify_chain_and_anchor(self, session: Session,
                                key: CheckpointKey) -> tuple:
        """Named chain/anchor problems; empty means consumable.
        Bounded/incremental form: see ``verify_chain_context``."""
        return self.verify_chain_context(session, key).problems

    def sync_persisted(self, session: Session, key: CheckpointKey, *,
                       verified_through_batch_seq=None,
                       verified_context=None, generation=None):
        """Fold verified event-log coverage into Persisted.

        With ``verified_context`` (the boot path) the chain/anchor
        verification already done in this transaction is reused --
        no head reload, no anchor recheck, no reverification.
        Without it, verification runs here once.  Incremental by
        ``last_batch_seq`` and by the trusted horizon: settled
        history is neither rescanned nor reloaded, heads page by
        cursor, and folded intervals merge as they stream."""
        key = key.normalized()
        if verified_context is not None:
            if verified_context.key.scope != key.scope:
                return None, ("verified_context_scope_mismatch",)
            if verified_context.problems:
                return None, verified_context.problems
            through = verified_context.through_batch_seq
            tail_fp = verified_context.tail_head_fingerprint
            trusted_seq = verified_context.trusted_through_batch_seq
            verified_total = verified_context.verified_event_total
        else:
            context = self.verify_chain_context(session, key)
            if context.problems:
                return None, context.problems
            through = context.through_batch_seq
            if verified_through_batch_seq is not None:
                through = min(through, verified_through_batch_seq) \
                    if through is not None \
                    else verified_through_batch_seq
            tail_fp = context.tail_head_fingerprint \
                if through == context.through_batch_seq else None
            trusted_seq = context.trusted_through_batch_seq
            verified_total = context.verified_event_total \
                if through == context.through_batch_seq else None
        if through is None:
            return None, ("awaiting_batch",)
        rows_by_point = self._rows(session, key)
        persisted_row = rows_by_point.get(ProgressPoint.PERSISTED)
        last_synced = persisted_row.last_batch_seq \
            if persisted_row is not None else None
        coverage = _coverage_of(persisted_row) \
            if persisted_row is not None else []
        coverage_starts = [cov_start for cov_start, _ in coverage]

        def _covered(start, end):
            idx = bisect.bisect_right(coverage_starts, start) - 1
            return idx >= 0 and end <= coverage[idx][1]

        # Completeness of the claimed fold: a trusted horizon at or
        # past the claim proves it without touching settled rows.
        # Otherwise (legacy claim) page the claimed heads and check
        # each uncovered head's actual rows, count matched.
        coverage_complete = False
        if persisted_row is not None and last_synced is not None:
            claimed = min(last_synced, through)
            if trusted_seq is not None and trusted_seq >= claimed:
                coverage_complete = True
            else:
                coverage_complete = True
                cursor = 0
                while coverage_complete:
                    heads = session.execute(
                        select(MarketEventBatchHead).where(
                            MarketEventBatchHead.venue == key.venue,
                            MarketEventBatchHead.market == key.market,
                            MarketEventBatchHead.symbol == key.symbol,
                            MarketEventBatchHead.batch_seq > cursor,
                            MarketEventBatchHead.batch_seq <= claimed)
                        .order_by(MarketEventBatchHead.batch_seq)
                        .limit(250)).scalars().all()
                    if not heads:
                        break
                    for head in heads:
                        cursor = head.batch_seq
                        if _covered(head.id_min, head.id_max):
                            continue
                        actual = session.execute(
                            select(MarketEventLog.agg_id,
                                   MarketEventLog.window_n).where(
                                MarketEventLog.venue == key.venue,
                                MarketEventLog.market == key.market,
                                MarketEventLog.symbol == key.symbol,
                                MarketEventLog.batch_seq
                                == head.batch_seq)).all()
                        if len(actual) != head.event_count or not all(
                                _covered(
                                    agg - (w if type(w) is int
                                           and w > 1 else 1) + 1, agg)
                                for agg, w in actual):
                            coverage_complete = False
                            break
                    if len(heads) < 250:
                        break
        if persisted_row is not None and coverage_complete \
                and last_synced is not None and last_synced >= through:
            state = self._state(persisted_row, ProgressPoint.PERSISTED)
            if tail_fp:
                self._record_verified_horizon(
                    session, key, through, tail_fp, verified_total)
            return state, ()
        stmt = select(
            MarketEventLog.agg_id, MarketEventLog.window_n).where(
            MarketEventLog.venue == key.venue,
            MarketEventLog.market == key.market,
            MarketEventLog.symbol == key.symbol,
            MarketEventLog.batch_seq <= through)
        if last_synced is not None and coverage_complete:
            stmt = stmt.where(MarketEventLog.batch_seq > last_synced)
        # Stream in agg order and merge on the fly: memory follows
        # holes, never the folded interval count.
        intervals: list = []
        for seen, (agg_id, window_n) in enumerate(session.execute(
                stmt.order_by(MarketEventLog.agg_id)
                .execution_options(stream_results=True,
                                   yield_per=1000)), start=1):
            window = window_n if type(window_n) is int \
                and window_n > 1 else 1
            start_i, end_i = agg_id - window + 1, agg_id
            if intervals and start_i <= intervals[-1][1] + 1:
                if end_i > intervals[-1][1]:
                    intervals[-1] = (intervals[-1][0], end_i)
            else:
                intervals.append((start_i, end_i))
            _cooperative_yield(seen)
        folded_through = through if last_synced is None \
            else max(last_synced, through)
        if not intervals and persisted_row is not None:
            if last_synced is None or last_synced < through:
                state = self._apply(
                    session, key, ProgressPoint.PERSISTED, [],
                    last_batch_seq=through, generation=generation)
            else:
                state = self._state(
                    persisted_row, ProgressPoint.PERSISTED)
        else:
            state = self._apply(
                session, key, ProgressPoint.PERSISTED, intervals,
                last_batch_seq=folded_through, generation=generation)
        # Record the trusted horizon only over the verified tail
        # actually folded here, in the same transaction.
        if tail_fp and folded_through == through:
            self._record_verified_horizon(
                session, key, through, tail_fp, verified_total)
        return state, ()

    def record_persisted_intervals(self, session: Session,
                                   key: CheckpointKey, intervals, *,
                                   batch_seq=None) -> PointState:
        """Writer path: the batch, its head and the tail anchor are
        landing in this same transaction, so the intervals just
        written are persisted by construction.  Consumption still
        verifies chain+anchor before use at boot/resume."""
        state = self._apply(session, key, ProgressPoint.PERSISTED,
                            intervals, last_batch_seq=batch_seq)
        # Extend the trusted horizon only contiguously: this batch
        # was constructed and anchored in this transaction, and its
        # prev link must name the previously verified head (or be
        # the scope's first batch).  A gap leaves the horizon where
        # it was; boot then verifies the unproven segment in full.
        if type(batch_seq) is int:
            head = session.execute(
                select(MarketEventBatchHead.fingerprint,
                       MarketEventBatchHead.prev_fingerprint,
                       MarketEventBatchHead.event_count).where(
                    MarketEventBatchHead.venue == key.venue,
                    MarketEventBatchHead.market == key.market,
                    MarketEventBatchHead.symbol == key.symbol,
                    MarketEventBatchHead.batch_seq
                    == batch_seq)).first()
            row = self._rows(session, key).get(
                ProgressPoint.PERSISTED)
            if head is not None and row is not None:
                trusted = row.verified_batch_seq
                if trusted == batch_seq - 1 \
                        and head.prev_fingerprint \
                        == row.verified_head_fingerprint \
                        and row.verified_event_total is not None:
                    self._record_verified_horizon(
                        session, key, batch_seq, head.fingerprint,
                        row.verified_event_total + head.event_count)
                elif trusted is None and batch_seq == 1 \
                        and head.prev_fingerprint == "":
                    self._record_verified_horizon(
                        session, key, batch_seq, head.fingerprint,
                        head.event_count)
        return state

    # -- Evaluated / Financially committed -----------------------------
    def _deposits_covering(self, session, key, start, end):
        deposits = session.execute(
            select(
                EvaluationIntervalDeposit.interval_start_agg_id,
                EvaluationIntervalDeposit.interval_end_agg_id,
                EvaluationIntervalDeposit.result_fingerprint).where(
                EvaluationIntervalDeposit.venue == key.venue,
                EvaluationIntervalDeposit.market == key.market,
                EvaluationIntervalDeposit.symbol == key.symbol,
                EvaluationIntervalDeposit.interval_end_agg_id >= start,
                EvaluationIntervalDeposit.interval_start_agg_id <= end)
            .order_by(EvaluationIntervalDeposit.interval_start_agg_id)
            .execution_options(stream_results=True, yield_per=250))
        cursor = start
        covering = []
        for deposit in deposits:
            if deposit.interval_end_agg_id < cursor:
                continue
            if deposit.interval_start_agg_id > cursor:
                break
            covering.append(deposit)
            cursor = max(cursor, deposit.interval_end_agg_id + 1)
            if cursor > end:
                break
        return covering if cursor > end else None

    def _require_within_received(self, session, key, point,
                                 intervals) -> None:
        """Explicit guard (reviewer 20854): Evaluated and
        Financially committed never advance past the Received
        bound, even while a pre-existing persisted>received
        violation stands and marker+deposits alone would allow
        it.  Judged on the resulting contiguous bound, before any
        mutation; an advance that does not raise the bound past
        Received (coverage above a hole, or healing Received
        first) is untouched.  A missing Received point bounds at
        the shared origin-1, so nothing is certified over an
        unproven intake horizon."""
        if not intervals:
            return
        rows = self._rows(session, key)
        origin = self._origin(
            session, key,
            candidate_start=min(s for s, _e in intervals))
        if origin is None:
            return  # _apply raises progress_origin_unknown
        received = self._state(
            rows.get(ProgressPoint.RECEIVED),
            ProgressPoint.RECEIVED).contiguous_bound
        if received is None:
            received = origin - 1
        current = self._state(
            rows.get(point), point).contiguous_bound
        if current is None:
            current = origin - 1
        existing = _coverage_of(rows[point]) if point in rows else []
        bound, _holes, _max_seen = contiguous_state(
            origin, merge_intervals(existing + list(intervals)),
            hole_reason=f"{point.value}_gap")
        if bound is not None and bound > received \
                and bound > current:
            raise ProgressOrderingError(
                f"ordering:{point.value}>received:"
                f"{bound}>{received}")

    def mark_evaluated(self, session: Session, key: CheckpointKey, *,
                       start: int, end: int, generation: int
                       ) -> PointState:
        """Evaluated coverage for [start, end]: requires the
        authoritative marker to cover it and interval deposits to
        cover it without a hole -- an ambiguous held interval is a
        hole, never progress."""
        key = key.normalized()
        marker = session.execute(
            select(EvaluationCheckpoint).where(
                EvaluationCheckpoint.venue == key.venue,
                EvaluationCheckpoint.market == key.market,
                EvaluationCheckpoint.symbol == key.symbol)
        ).scalar_one_or_none()
        if marker is None or marker.last_evaluated_agg_id is None \
                or marker.last_evaluated_agg_id < end:
            raise ProgressOrderingError(
                f"evaluated_without_marker:{start}-{end}")
        if self._deposits_covering(session, key, start, end) is None:
            raise ProgressOrderingError(
                f"evaluated_without_deposit_coverage:{start}-{end}")
        self._require_within_received(
            session, key, ProgressPoint.EVALUATED, [(start, end)])
        return self._apply(session, key, ProgressPoint.EVALUATED,
                           [(start, end)], generation=generation)

    def mark_financially_committed(
            self, session: Session, key: CheckpointKey, *,
            start: int, end: int, generation: int,
            outbox_intent_keys=(), no_transition: bool = False
    ) -> PointState:
        """Financially committed for [start, end]: every covering
        deposit has linked result rows committed, and either the
        caller declares its outbox intent keys committed in this
        same transaction or the interval is proven no-transition by
        its evaluated action row.  Without that proof the bound
        stays behind with a named hole -- never assumed."""
        key = key.normalized()
        deposits = self._deposits_covering(session, key, start, end)
        if deposits is None or any(
                d.result_fingerprint is None for d in deposits):
            raise ProgressOrderingError(
                f"financial_without_linked_results:{start}-{end}")
        if no_transition:
            evaluated_row = session.execute(
                select(EvaluationResult).where(
                    EvaluationResult.venue == key.venue,
                    EvaluationResult.market == key.market,
                    EvaluationResult.symbol == key.symbol,
                    EvaluationResult.action == "evaluated",
                    EvaluationResult.agg_start <= start,
                    EvaluationResult.agg_end >= end)
                .order_by(EvaluationResult.id)
            ).scalars().first()
            if evaluated_row is None:
                raise ProgressOrderingError(
                    f"financial_no_transition_unproven:{start}-{end}")
        elif not outbox_intent_keys:
            raise ProgressOrderingError(
                f"financial_outbox_proof_required:{start}-{end}")
        self._require_within_received(
            session, key, ProgressPoint.FINANCIALLY_COMMITTED,
            [(start, end)])
        return self._apply(
            session, key, ProgressPoint.FINANCIALLY_COMMITTED,
            [(start, end)], generation=generation)

    def backfill_evaluated_from_deposits(self, session: Session,
                                         key: CheckpointKey):
        """Boot reconciliation: evaluated coverage from the deposits
        and marker that already committed before progress rows
        existed (or before a crash between deposit and progress in
        a pre-progress schema).  Financially committed is *not*
        backfilled here: outbox proof is the resumer's explicit
        reconciliation, never assumed from a deposit alone."""
        key = key.normalized()
        marker = session.execute(
            select(
                EvaluationCheckpoint.last_evaluated_agg_id,
                EvaluationCheckpoint.generation).where(
                EvaluationCheckpoint.venue == key.venue,
                EvaluationCheckpoint.market == key.market,
                EvaluationCheckpoint.symbol == key.symbol)
        ).first()
        if marker is None or marker.last_evaluated_agg_id is None:
            return None
        evaluated_row = self._rows(session, key).get(
            ProgressPoint.EVALUATED)
        bound = evaluated_row.contiguous_bound \
            if evaluated_row is not None else None
        if bound is not None and bound >= marker.last_evaluated_agg_id:
            return None  # already folded; settled deposits not rescanned
        stmt = select(
            EvaluationIntervalDeposit.interval_start_agg_id,
            EvaluationIntervalDeposit.interval_end_agg_id).where(
            EvaluationIntervalDeposit.venue == key.venue,
            EvaluationIntervalDeposit.market == key.market,
            EvaluationIntervalDeposit.symbol == key.symbol,
            EvaluationIntervalDeposit.interval_end_agg_id
            <= marker.last_evaluated_agg_id)
        if bound is not None:
            stmt = stmt.where(
                EvaluationIntervalDeposit.interval_end_agg_id > bound)
        intervals = []
        for start_i, end_i in session.execute(
                stmt.order_by(
                    EvaluationIntervalDeposit.interval_start_agg_id)
                .execution_options(stream_results=True,
                                   yield_per=1000)):
            if intervals and start_i <= intervals[-1][1] + 1:
                intervals[-1] = (intervals[-1][0],
                                 max(intervals[-1][1], end_i))
            else:
                intervals.append((start_i, end_i))
        if not intervals:
            return None
        # Same explicit guard as mark_evaluated: deposits+marker
        # never certify evaluation past the Received bound while
        # persisted>received stands unhealed (reviewer 20854).
        # Boot re-anchors Received from the verified log before
        # this runs, so a healable scope passes here healed.
        self._require_within_received(
            session, key, ProgressPoint.EVALUATED, intervals)
        return self._apply(
            session, key, ProgressPoint.EVALUATED, intervals,
            generation=marker.generation)

    # -- Evidence complete ----------------------------------------------
    def declare_archive_intent(self, session: Session,
                               key: CheckpointKey, *, start: int,
                               end: int, object_key: str,
                               object_fingerprint: str,
                               object_size: int) -> EvidenceManifest:
        """PENDING manifest declared in the caller's transaction
        (archive outbox, section 5.2).  Idempotent per object key;
        same key with different content is a named conflict."""
        key = key.normalized()
        existing = session.execute(
            select(EvidenceManifest).where(
                EvidenceManifest.object_key == object_key)
        ).scalar_one_or_none()
        if existing is not None:
            if existing.venue != key.venue \
                    or existing.market != key.market \
                    or existing.symbol != key.symbol \
                    or existing.object_fingerprint != object_fingerprint \
                    or existing.object_size != object_size \
                    or existing.interval_start_agg_id != start \
                    or existing.interval_end_agg_id != end:
                raise ProgressConflictError(
                    f"evidence_manifest_conflict:{object_key}")
            return existing
        manifest = EvidenceManifest(
            venue=key.venue, market=key.market, symbol=key.symbol,
            interval_start_agg_id=start, interval_end_agg_id=end,
            object_key=object_key,
            object_fingerprint=object_fingerprint,
            object_size=object_size, status="PENDING")
        session.add(manifest)
        session.flush()
        return manifest

    def _recompute_evidence(self, session, key) -> PointState | None:
        intervals = []
        for start_i, end_i in session.execute(
                select(EvidenceManifest.interval_start_agg_id,
                       EvidenceManifest.interval_end_agg_id).where(
                    EvidenceManifest.venue == key.venue,
                    EvidenceManifest.market == key.market,
                    EvidenceManifest.symbol == key.symbol,
                    EvidenceManifest.status == "COMMITTED")
                .order_by(EvidenceManifest.interval_start_agg_id)
                .execution_options(stream_results=True,
                                   yield_per=250)):
            if intervals and start_i <= intervals[-1][1] + 1:
                intervals[-1] = (intervals[-1][0],
                                 max(intervals[-1][1], end_i))
            else:
                intervals.append((start_i, end_i))
        rows = self._rows(session, key)
        if not intervals and ProgressPoint.EVIDENCE_COMPLETE not in rows:
            return None
        return self._apply(session, key, ProgressPoint.EVIDENCE_COMPLETE,
                           intervals, replace_coverage=True)

    def commit_evidence_manifest(self, session: Session,
                                 key: CheckpointKey, *,
                                 object_key: str,
                                 readback_fingerprint: str,
                                 readback_size: int):
        """COMMITTED only after read-back size+fingerprint verify.
        A mismatch quarantines the manifest named and advances
        nothing.  Returns (state_or_None, problems).  An ordering
        refusal (evidence beyond Received) raises after the status
        flush, so the caller rolls its transaction back whole --
        the flush-only contract of this store."""
        key = key.normalized()
        manifest = session.execute(
            select(EvidenceManifest).where(
                EvidenceManifest.object_key == object_key)
        ).scalar_one_or_none()
        if manifest is None:
            return None, (f"evidence_manifest_missing:{object_key}",)
        if manifest.venue != key.venue or manifest.market != key.market \
                or manifest.symbol != key.symbol:
            return None, (f"evidence_manifest_scope_mismatch:{object_key}",)
        if manifest.status == "COMMITTED":
            state = self._recompute_evidence(session, key)
            return state, ()
        if readback_fingerprint != manifest.object_fingerprint \
                or readback_size != manifest.object_size:
            manifest.status = "QUARANTINED"
            manifest.readback_fingerprint = readback_fingerprint
            manifest.readback_size = readback_size
            manifest.updated_at = datetime.now(timezone.utc)
            session.flush()
            return None, (f"evidence_readback_mismatch:{object_key}",)
        manifest.status = "COMMITTED"
        manifest.readback_fingerprint = readback_fingerprint
        manifest.readback_size = readback_size
        manifest.committed_at = datetime.now(timezone.utc)
        manifest.updated_at = manifest.committed_at
        session.flush()
        return self._recompute_evidence(session, key), ()

    def reconcile_manifests(self, session: Session, key: CheckpointKey,
                            *, now=None, orphan_after_seconds: int = 3600,
                            object_probe=None) -> tuple:
        """Boot reconciliation of ambiguous archive commitments
        (section 5.1 step 4): a PENDING manifest past its deadline
        whose object probes present with matching fingerprint is
        adopted COMMITTED; without a matching object it is ORPHAN
        named.  A COMMITTED manifest whose object probes missing is
        MISSING_INCIDENT: Evidence complete regresses to the
        remaining committed coverage and PostgreSQL evidence
        deletion is blocked named.  ``object_probe(object_key)``
        returns (fingerprint, size) or None (confirmed absence).
        No probe wired -- or a probe that fails -- is NOT confirmed
        absence: the manifest keeps its status, coverage is
        untouched, and the missing provider is named as a blocker
        (``evidence_manifest_probe_unavailable``) for every case
        evidence completeness depends on: a PENDING manifest of any
        age (not only past the orphan TTL), a COMMITTED manifest,
        and a scope with no manifests at all.  Only a probe that
        actually ran may adopt, orphan or regress."""
        key = key.normalized()
        now = now or datetime.now(timezone.utc)
        problems = []
        changed = False
        cursor = 0
        seen_any = False
        while True:
            manifests = session.execute(
                select(EvidenceManifest).where(
                    EvidenceManifest.venue == key.venue,
                    EvidenceManifest.market == key.market,
                    EvidenceManifest.symbol == key.symbol,
                    EvidenceManifest.id > cursor)
                .order_by(EvidenceManifest.id)
                .limit(250)).scalars().all()
            if not manifests:
                break
            seen_any = True
            for manifest in manifests:
                if manifest.status not in ("PENDING", "COMMITTED"):
                    continue
                if object_probe is None:
                    # Provider absent != object absent: no ORPHAN
                    # conversion, no incident and no coverage change
                    # without evidence of loss; name the blocker
                    # instead, whatever the manifest's age or status.
                    problems.append(
                        "evidence_manifest_probe_unavailable:"
                        f"{manifest.object_key}")
                    continue
                try:
                    probe = object_probe(manifest.object_key)
                except Exception:
                    # A failed probe confirms nothing: no adoption, no
                    # orphan, no incident, no regression; name the
                    # unavailable provider.
                    problems.append(
                        "evidence_manifest_probe_unavailable:"
                        f"{manifest.object_key}")
                    continue
                created = manifest.created_at
                if created is not None and created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                if manifest.status == "PENDING":
                    if created is None or now - created <= timedelta(
                            seconds=orphan_after_seconds):
                        # Still inside its deadline: the probe ran (so
                        # the provider is available) but nothing is
                        # adopted or orphaned before the deadline.
                        continue
                    if probe is not None and probe[0] == \
                            manifest.object_fingerprint \
                            and probe[1] == manifest.object_size:
                        manifest.status = "COMMITTED"
                        manifest.readback_fingerprint = probe[0]
                        manifest.readback_size = probe[1]
                        manifest.committed_at = now
                        problems.append(
                            f"evidence_orphan_adopted:{manifest.object_key}")
                    else:
                        manifest.status = "ORPHAN"
                        problems.append(
                            f"evidence_manifest_orphan:{manifest.object_key}")
                    manifest.updated_at = now
                    changed = True
                elif probe is None:  # COMMITTED, confirmed absence
                    manifest.status = "MISSING_INCIDENT"
                    manifest.updated_at = now
                    changed = True
                    problems.append(
                        "evidence_object_missing:"
                        f"{manifest.object_key}")
                    problems.append(
                        "postgres_evidence_deletion_blocked:"
                        f"{key.symbol}")
            cursor = manifests[-1].id
            if len(manifests) < 250:
                break
        if not seen_any and object_probe is None:
            problems.append(
                "evidence_manifest_probe_unavailable:scope:"
                f"{key.venue}:{key.market}:{key.symbol}"
                ":no_manifests")
        if changed:
            session.flush()
            self._recompute_evidence(session, key)
        if len(problems) > 100:
            problems = problems[:100] + ["evidence_problems:+more"]
        return tuple(problems)

    # -- verify before use ----------------------------------------------
    def verify_before_use(self, session: Session, key: CheckpointKey
                          ) -> tuple:
        """Everything that must hold before any progress bound is
        consumed at boot: chain + anchor verify, ordering holds,
        progress rows recompute, evaluated agrees with the marker.
        Empty tuple means usable; anything else is a named blocker
        and the resumer consumes nothing over it."""
        key = key.normalized()
        problems = list(self.verify_chain_and_anchor(session, key))
        snapshot = self.snapshot(session, key)
        # evaluated_progress_missing_for_marker is reconcilable at
        # boot by backfill, so it is reported by snapshot but does
        # not by itself block verify-before-use after reconcile;
        # the resumer backfills before calling this.  Keep it a
        # blocker here: consumption before reconcile is exactly
        # what must not happen.
        problems.extend(snapshot.violations)
        return tuple(problems)
