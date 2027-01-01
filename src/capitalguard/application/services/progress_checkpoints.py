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
        # Evidence regressing on a missing object is the one named
        # exception to monotonicity (section 5.2 incident); it can
        # only lower the evidence bound, never break the chain.
        if violations:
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
        row.updated_at = datetime.now(timezone.utc)
        session.flush()
        return points[point]

    # -- Received ------------------------------------------------------
    def record_received(self, session: Session, key: CheckpointKey,
                        receipts, *, origin_explicit=None) -> PointState:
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
            origin_explicit=origin_explicit)

    def _missing_receipt_log_rows(self, session, key, *,
                                  through_batch_seq=None):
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
        return session.execute(
            stmt.order_by(MarketEventLog.agg_id)).all()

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
                                  through_batch_seq=None) -> int:
        """Boot reconciliation for scopes persisted before receipts
        existed: reconstruct each missing receipt from the log row's
        own receive time, named ``legacy_log_reconcile``.  Returns
        how many receipts were reconstructed; coverage then covers
        exactly what the log proves was received.  With
        ``through_batch_seq`` only batches up to it reconcile (the
        live advance path repairing a pre-progress scope in its own
        transaction, once, instead of failing ordering forever)."""
        key = key.normalized()
        missing = self._missing_receipt_log_rows(
            session, key, through_batch_seq=through_batch_seq)
        rows = self._rows(session, key)
        received_row = rows.get(ProgressPoint.RECEIVED)
        if not missing and received_row is not None:
            # Receipts complete and coverage row present: coverage
            # was folded when each receipt landed.  Nothing to scan.
            return 0
        receipts = [self._legacy_receipt(row) for row in missing]
        if received_row is None:
            # Coverage row absent (pre-progress scope, or lost):
            # fold the intervals of receipts that already exist too,
            # bounded to the same batch horizon when one is named.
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
            intervals = [(int(first), int(agg)) for first, agg
                         in session.execute(stmt)]
            intervals.extend(
                (r.first_agg_id, r.agg_id) for r in receipts)
            if not intervals:
                return 0
            # Insert the missing receipts, then fold every interval.
            if receipts:
                self._insert_receipts(session, key, receipts)
            self._apply(session, key, ProgressPoint.RECEIVED, intervals)
            return len(receipts)
        if receipts:
            self.record_received(session, key, receipts)
        return len(receipts)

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
    def verify_chain_and_anchor(self, session: Session,
                                key: CheckpointKey) -> tuple:
        """Verify-before-use over the whole scope chain: batch
        sequence, prev links, every head fingerprint recomputed
        from its rows, and the tail anchor.  Returns named problems;
        empty means the persisted log may be consumed.

        Rows stream column-only grouped by batch (never the whole
        scope as ORM objects in memory) and the scan yields
        cooperatively, so boot verification on a small CPU quota
        cannot starve /live into a platform restart loop; the
        verification itself is unchanged and complete."""
        key = key.normalized()
        heads = session.execute(
            select(MarketEventBatchHead).where(
                MarketEventBatchHead.venue == key.venue,
                MarketEventBatchHead.market == key.market,
                MarketEventBatchHead.symbol == key.symbol)
            .order_by(MarketEventBatchHead.batch_seq)).scalars().all()
        from capitalguard.application.services.event_log_shadow import (
            tail_anchor_problems)
        problems = list(tail_anchor_problems(session, key.scope, heads))
        if not heads:
            return tuple(problems)
        from capitalguard.domain.market_event import MarketEvent
        row_stream = iter(session.execute(
            select(
                MarketEventLog.batch_seq, MarketEventLog.agg_id,
                MarketEventLog.price, MarketEventLog.qty,
                MarketEventLog.event_time_ms,
                MarketEventLog.receive_time_ms,
                MarketEventLog.sequence_state,
                MarketEventLog.window_n, MarketEventLog.low,
                MarketEventLog.high, MarketEventLog.event_time_end_ms,
                MarketEventLog.legs_json, MarketEventLog.fingerprint)
            .where(
                MarketEventLog.venue == key.venue,
                MarketEventLog.market == key.market,
                MarketEventLog.symbol == key.symbol)
            .order_by(MarketEventLog.batch_seq,
                      MarketEventLog.position)
            .execution_options(stream_results=True, yield_per=1000)))
        pending = next(row_stream, None)
        seen_rows = 0
        prev_fp = ""
        expected_seq = None
        for head in heads:
            if expected_seq is not None and head.batch_seq != expected_seq:
                problems.append(f"missing_batch_seq:{expected_seq}")
            expected_seq = head.batch_seq + 1
            if head.prev_fingerprint != prev_fp:
                problems.append(f"prev_link_broken:{head.batch_seq}")
            prev_fp = head.fingerprint
            # Skip orphan rows whose batch has no head (ignored
            # exactly as before), then collect this batch only.
            while pending is not None and pending.batch_seq < head.batch_seq:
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
                    receive_time_ms=row.receive_time_ms, source="live",
                    sequence_state=row.sequence_state,
                    window_n=row.window_n, low=row.low, high=row.high,
                    event_time_end_ms=row.event_time_end_ms,
                    legs_json=row.legs_json)
                if event.fingerprint() != row.fingerprint:
                    problems.append(
                        f"event_tampered:{head.batch_seq}:{row.agg_id}")
                window = row.window_n if type(row.window_n) is int \
                    and row.window_n > 1 else 1
                row_start, row_end = row.agg_id - window + 1, row.agg_id
                if row_start < head.id_min or row_end > head.id_max:
                    problems.append(
                        f"row_outside_head_range:{head.batch_seq}:"
                        f"{row.agg_id}")
            if batch_fingerprint(
                    scope=key.scope, batch_seq=head.batch_seq,
                    id_min=head.id_min, id_max=head.id_max,
                    event_fingerprints=[r.fingerprint for r in rows],
                    prev_fingerprint=head.prev_fingerprint) \
                    != head.fingerprint:
                problems.append(f"batch_tampered:{head.batch_seq}")
        return tuple(problems)

    def sync_persisted(self, session: Session, key: CheckpointKey, *,
                       verified_through_batch_seq=None):
        """Fold verified event-log coverage into Persisted.

        Without ``verified_through_batch_seq`` the whole chain and
        anchor verify first and any problem blocks the advance
        named (returns ``(state_or_None, problems)``).  With it, the
        caller has just verified that segment inside this same
        transaction (the checkpoint advance path) and only batches
        up to it fold in; the anchor still checks.  Incremental by
        ``last_batch_seq`` so a live flush never rescans the log."""
        key = key.normalized()
        heads = session.execute(
            select(MarketEventBatchHead).where(
                MarketEventBatchHead.venue == key.venue,
                MarketEventBatchHead.market == key.market,
                MarketEventBatchHead.symbol == key.symbol)
            .order_by(MarketEventBatchHead.batch_seq)).scalars().all()
        if not heads:
            return None, ("awaiting_batch",)
        if verified_through_batch_seq is None:
            problems = self.verify_chain_and_anchor(session, key)
            if problems:
                return None, problems
            through = heads[-1].batch_seq
        else:
            from capitalguard.application.services.event_log_shadow import (
                tail_anchor_problems)
            problems = tuple(tail_anchor_problems(
                session, key.scope, heads))
            if problems:
                return None, problems
            through = verified_through_batch_seq
        rows_by_point = self._rows(session, key)
        persisted_row = rows_by_point.get(ProgressPoint.PERSISTED)
        last_synced = persisted_row.last_batch_seq \
            if persisted_row is not None else None
        # Incremental folding trusts last_batch_seq only when the
        # stored coverage actually covers the interval of every
        # actual log row in the batches it claims folded.  A writer
        # landing the first post-progress batch on a legacy scope
        # sets last_batch_seq past batches whose coverage was never
        # folded; trusting it would strand the persisted bound at
        # origin-1 forever and no later sync could repair it, so a
        # missing row interval refolds the whole verified horizon
        # once.  Completeness is per actual row, never per head
        # range: a permanent hole between rows inside one batch
        # leaves the head's [id_min, id_max] uncovered forever, and
        # checking the range made every repeated sync refold the
        # entire log (reviewer HOLD 20132-20134).  The hole stays a
        # named hole capping the bound; it is not missing coverage.
        # Batches past last_batch_seq are the incremental fold set,
        # not part of completeness -- counting them would likewise
        # force a full refold on every sync that folds a new batch.
        # Bounded: a head whose whole range is covered needs no row
        # fetch (verify-before-use enforces every row interval lies
        # inside its head range, so each such row is covered); only
        # heads whose range is not fully covered fetch their actual
        # rows (interval columns only) and check each row interval,
        # with the row count matched to the head so a deleted row
        # cannot pass as complete.
        coverage = _coverage_of(persisted_row) \
            if persisted_row is not None else []

        coverage_starts = [cov_start for cov_start, _ in coverage]

        def _covered(start, end):
            idx = bisect.bisect_right(coverage_starts, start) - 1
            return idx >= 0 and end <= coverage[idx][1]

        coverage_complete = False
        if persisted_row is not None and last_synced is not None:
            claimed_through = min(last_synced, through)
            uncovered_heads = [
                h for h in heads
                if h.batch_seq <= claimed_through
                and not _covered(h.id_min, h.id_max)]
            if not uncovered_heads:
                coverage_complete = True
            else:
                actual_rows = session.execute(
                    select(MarketEventLog.batch_seq,
                           MarketEventLog.agg_id,
                           MarketEventLog.window_n).where(
                        MarketEventLog.venue == key.venue,
                        MarketEventLog.market == key.market,
                        MarketEventLog.symbol == key.symbol,
                        MarketEventLog.batch_seq.in_(
                            [h.batch_seq for h in uncovered_heads]))
                ).all()
                counts: dict = {}
                for batch_seq, _agg_id, _window_n in actual_rows:
                    counts[batch_seq] = counts.get(batch_seq, 0) + 1
                coverage_complete = all(
                    counts.get(h.batch_seq, 0) == h.event_count
                    for h in uncovered_heads) and all(
                    _covered(
                        agg_id - (window_n if type(window_n) is int
                                  and window_n > 1 else 1) + 1,
                        agg_id)
                    for _batch_seq, agg_id, window_n in actual_rows)
        stmt = select(
            MarketEventLog.agg_id, MarketEventLog.window_n).where(
            MarketEventLog.venue == key.venue,
            MarketEventLog.market == key.market,
            MarketEventLog.symbol == key.symbol,
            MarketEventLog.batch_seq <= through)
        if last_synced is not None and coverage_complete:
            stmt = stmt.where(MarketEventLog.batch_seq > last_synced)
        intervals = []
        for seen, (agg_id, window_n) in enumerate(
                session.execute(stmt.execution_options(
                    stream_results=True, yield_per=1000)), start=1):
            window = window_n if type(window_n) is int \
                and window_n > 1 else 1
            intervals.append((agg_id - window + 1, agg_id))
            _cooperative_yield(seen)
        if not intervals and persisted_row is not None:
            if last_synced is None or last_synced < through:
                # Coverage already covers the horizon; only the
                # folded-through marker lags.  Advance it so later
                # syncs stay incremental.
                state = self._apply(
                    session, key, ProgressPoint.PERSISTED, [],
                    last_batch_seq=through)
                return state, ()
            return self._state(persisted_row, ProgressPoint.PERSISTED), ()
        # A repair sync to an earlier horizon never regresses the
        # folded-through marker past batches already claimed folded;
        # their completeness is rechecked on the next sync whose
        # horizon reaches them.
        folded_through = through if last_synced is None \
            else max(last_synced, through)
        state = self._apply(
            session, key, ProgressPoint.PERSISTED, intervals,
            last_batch_seq=folded_through)
        return state, ()

    def record_persisted_intervals(self, session: Session,
                                   key: CheckpointKey, intervals, *,
                                   batch_seq=None) -> PointState:
        """Writer path: the batch, its head and the tail anchor are
        landing in this same transaction, so the intervals just
        written are persisted by construction.  Consumption still
        verifies chain+anchor before use at boot/resume."""
        return self._apply(session, key, ProgressPoint.PERSISTED,
                           intervals, last_batch_seq=batch_seq)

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
        ).all()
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
        deposits = session.execute(
            select(
                EvaluationIntervalDeposit.interval_start_agg_id,
                EvaluationIntervalDeposit.interval_end_agg_id).where(
                EvaluationIntervalDeposit.venue == key.venue,
                EvaluationIntervalDeposit.market == key.market,
                EvaluationIntervalDeposit.symbol == key.symbol)
            .order_by(EvaluationIntervalDeposit.interval_start_agg_id)
        ).all()
        if not deposits:
            return None
        marker = session.execute(
            select(
                EvaluationCheckpoint.last_evaluated_agg_id,
                EvaluationCheckpoint.generation).where(
                EvaluationCheckpoint.venue == key.venue,
                EvaluationCheckpoint.market == key.market,
                EvaluationCheckpoint.symbol == key.symbol)
        ).first()
        if marker is None or marker.last_evaluated_agg_id is None:
            # Deposits without the authoritative marker are an
            # inconsistency snapshot names; evaluated coverage is
            # never claimed from deposits alone.
            return None
        # Only deposits the marker actually covers: a deposit past
        # the marker must not push Evaluated beyond it.
        covered = [d for d in deposits
                   if d.interval_end_agg_id
                   <= marker.last_evaluated_agg_id]
        if not covered:
            return None
        return self._apply(
            session, key, ProgressPoint.EVALUATED,
            [(d.interval_start_agg_id, d.interval_end_agg_id)
             for d in covered],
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
        committed = session.execute(
            select(EvidenceManifest).where(
                EvidenceManifest.venue == key.venue,
                EvidenceManifest.market == key.market,
                EvidenceManifest.symbol == key.symbol,
                EvidenceManifest.status == "COMMITTED")).scalars().all()
        intervals = [(m.interval_start_agg_id, m.interval_end_agg_id)
                     for m in committed]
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
        manifests = session.execute(
            select(EvidenceManifest).where(
                EvidenceManifest.venue == key.venue,
                EvidenceManifest.market == key.market,
                EvidenceManifest.symbol == key.symbol)).scalars().all()
        if not manifests:
            if object_probe is None:
                # No manifests and no provider to verify evidence
                # completeness with: named scope blocker, never a
                # silent pass.
                problems.append(
                    "evidence_manifest_probe_unavailable:scope:"
                    f"{key.venue}:{key.market}:{key.symbol}"
                    ":no_manifests")
            return tuple(problems)
        changed = False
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
        if changed:
            session.flush()
            self._recompute_evidence(session, key)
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
