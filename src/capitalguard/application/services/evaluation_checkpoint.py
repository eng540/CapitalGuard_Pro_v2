"""Durable evaluation checkpoints and restart resume (architecture phase 2).

The checkpoint is the single resume point per (venue, market, symbol)
path.  Rules, from the approved blueprint (sections 3.3, 6.4 phase 2,
6.5 continuity tests 4-7):

* Ownership is acquired explicitly.  ``acquire`` is safe when two workers
  race to create the first row: the insert is ``ON CONFLICT DO NOTHING``
  on the path unique key, so exactly one racer creates generation 1 and
  the other then locks that row and takes generation 2 -- neither sees a
  unique-violation and no generation is ever shared.  ``advance`` never
  creates ownership implicitly and accepts only the row's exact current
  generation: a stale *or future* token is rejected whole.
* The marker advances only over a contiguous evaluated interval carried
  by a verified phase-1 event-log batch: the batch head must exist for
  this scope, its fingerprint must recompute from its rows, and its rows
  must cover every agg id in the interval.  The interval fingerprint is
  recomputed from the covering rows, never trusted from the caller.
* Re-advancing the identical interval -- same start, same end, same
  batch, same fingerprint -- is idempotent.  The same end with any of
  those differing is a conflict, rejected and reported, never silently
  chosen.  A gap never moves the marker.

Verify-before-use (blueprint 3.1): no interval advances, and no
recovery plan is handed out, over a batch whose chain segment from
the checkpoint's recorded batch to the candidate does not verify --
sequence, prev-fingerprint links, every head fingerprint recomputed
from its rows -- or whose scope tail anchor names a deleted or
mismatched batch.  Heads with no anchor row yet (pre-anchor
legacy batches), or heads beyond the anchored tail, are the
named blockers ``tail_anchor_missing`` / ``unanchored_tail_batch``:
no interval advances and no recovery plan is handed out over
unanchored data until an anchored write adopts it with its
cumulative total or it is otherwise verified -- a truncated
unanchored tail is never consumed as a shorter valid chain.

Transaction ownership: this service only flushes.  The caller commits the
checkpoint advance in the same transaction as the interval's results, so
results and marker are durable together or not at all.  No lifecycle rule
is read or changed here; this is progress bookkeeping only.

Fencing (blueprint 3.3, exact text): the generation is verified inside
the result-saving transaction itself, under the checkpoint row lock
(``SELECT ... FOR UPDATE`` on PostgreSQL) held until that transaction
commits -- never in a later checkpoint transaction after a result row
has already committed.  A stale worker therefore cannot commit a
financial result and only then be fenced at the marker: its whole
transaction is rejected with no partial effect, and the rejection names
the path, the worker generation and the current generation for the
owner.  Ownership transfer serializes on the same row lock, so a worker
cannot pass the check before a transfer and commit after it.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from capitalguard.domain.market_event import MarketEvent, batch_fingerprint
from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
    EvaluationCheckpoint, EvaluationIntervalDeposit, EvaluationResult,
)
from capitalguard.infrastructure.db.models.event_log import (
    MarketEventBatchHead,
    MarketEventLog,
)


@dataclass(frozen=True)
class CheckpointKey:
    venue: str
    market: str
    symbol: str

    def normalized(self) -> "CheckpointKey":
        return CheckpointKey(
            venue=self.venue.strip().lower(),
            market=self.market.strip().capitalize(),
            symbol=self.symbol.strip().upper(),
        )

    @property
    def scope(self) -> tuple:
        return (self.venue, self.market, self.symbol)


class AdvanceOutcome(Enum):
    ADVANCED = "advanced"
    ALREADY_RECORDED = "already_recorded"
    GAP = "gap"
    CONFLICT = "conflict"
    STALE_GENERATION = "stale_generation"
    NOT_ACQUIRED = "not_acquired"
    UNVERIFIED_BATCH = "unverified_batch"
    INVALID_INTERVAL = "invalid_interval"
    RESULT_WRITER_REQUIRED = "result_writer_required"


@dataclass(frozen=True)
class AdvanceResult:
    outcome: AdvanceOutcome
    last_evaluated_agg_id: int | None
    generation: int | None



@dataclass(frozen=True)
class RecoveryInterval:
    batch_seq: int
    start_agg_id: int
    end_agg_id: int


@dataclass(frozen=True)
class RecoveryPlan:
    """Verified contiguous unevaluated intervals after the checkpoint.

    ``blocked_reason`` names why the plan stops where it does (gap,
    unverified batch, anchor problem, awaiting batch/frontier); the
    plan never skips an unevaluated id and never repeats a recorded
    interval, so replaying it after a restart cannot repeat a
    financial effect -- advance itself is idempotent per interval."""
    key: CheckpointKey
    resume_after_agg_id: int | None
    intervals: tuple
    blocked_reason: str | None
    tail_anchored: bool


class StaleGenerationError(ValueError):
    """A worker tried to save results under a generation that is no
    longer current (or was never acquired).  Raised inside the
    result-saving transaction so the caller rolls it back whole: no
    financial event, result row or notice from the stale worker
    commits.  Carries the path and both generations for the owner
    rejection record (blueprint 3.3)."""

    def __init__(self, key: CheckpointKey, worker_generation,
                 current_generation):
        self.key = key
        self.worker_generation = worker_generation
        self.current_generation = current_generation
        super().__init__(
            "stale_generation_rejected:"
            f"{key.venue}:{key.market}:{key.symbol}"
            f":worker={worker_generation}:current={current_generation}")


def interval_fingerprint(key: CheckpointKey, *, start: int, end: int,
                         batch_seq: int, head_fingerprint: str,
                         row_fingerprints: list) -> str:
    """Canonical fingerprint of one evaluated interval in one batch."""
    canonical = "|".join([
        key.venue, key.market, key.symbol, str(start), str(end),
        str(batch_seq), head_fingerprint, ",".join(row_fingerprints),
    ])
    return hashlib.sha256(canonical.encode()).hexdigest()


def _row_interval(row: MarketEventLog) -> tuple:
    window = row.window_n if type(row.window_n) is int and row.window_n > 1 else 1
    return (row.agg_id - window + 1, row.agg_id)


def _row_event(row: MarketEventLog) -> MarketEvent:
    return MarketEvent(
        venue=row.venue, market=row.market, symbol=row.symbol,
        agg_id=row.agg_id, price=row.price, qty=row.qty,
        event_time_ms=row.event_time_ms,
        receive_time_ms=row.receive_time_ms, source="live",
        sequence_state=row.sequence_state, window_n=row.window_n,
        low=row.low, high=row.high,
        event_time_end_ms=row.event_time_end_ms, legs_json=row.legs_json)


def _head_pages(session, key, *, after_seq=0, through_seq=None,
                page_size=250):
    """Batch heads after ``after_seq`` in cursor pages: memory is
    one page however long the scope history grows."""
    cursor = after_seq or 0
    while True:
        stmt = select(MarketEventBatchHead).where(
            MarketEventBatchHead.venue == key.venue,
            MarketEventBatchHead.market == key.market,
            MarketEventBatchHead.symbol == key.symbol,
            MarketEventBatchHead.batch_seq > cursor)
        if through_seq is not None:
            stmt = stmt.where(
                MarketEventBatchHead.batch_seq <= through_seq)
        heads = session.execute(
            stmt.order_by(MarketEventBatchHead.batch_seq)
            .limit(max(1, int(page_size)))).scalars().all()
        if not heads:
            return
        yield from heads
        cursor = heads[-1].batch_seq
        if len(heads) < page_size:
            return


def _batch_rows(session, key, batch_seq):
    """One batch's rows, column-only, in position order (the
    composite scope/batch/position index serves this read)."""
    return session.execute(
        select(MarketEventLog.venue, MarketEventLog.market,
               MarketEventLog.symbol, MarketEventLog.agg_id,
               MarketEventLog.price, MarketEventLog.qty,
               MarketEventLog.event_time_ms,
               MarketEventLog.receive_time_ms,
               MarketEventLog.sequence_state, MarketEventLog.window_n,
               MarketEventLog.low, MarketEventLog.high,
               MarketEventLog.event_time_end_ms,
               MarketEventLog.legs_json, MarketEventLog.fingerprint)
        .where(MarketEventLog.venue == key.venue,
               MarketEventLog.market == key.market,
               MarketEventLog.symbol == key.symbol,
               MarketEventLog.batch_seq == batch_seq)
        .order_by(MarketEventLog.position)).all()


class EvaluationCheckpointStore:
    """Checkpoint reads/writes against a caller-owned session."""

    def _row(self, session: Session, key: CheckpointKey, *, lock: bool):
        stmt = select(EvaluationCheckpoint).where(
            EvaluationCheckpoint.venue == key.venue,
            EvaluationCheckpoint.market == key.market,
            EvaluationCheckpoint.symbol == key.symbol,
        )
        if lock and session.bind is not None \
                and session.bind.dialect.name == "postgresql":
            stmt = stmt.with_for_update()
        return session.execute(stmt).scalar_one_or_none()

    def get(self, session: Session, key: CheckpointKey) -> EvaluationCheckpoint | None:
        return self._row(session, key.normalized(), lock=False)

    def resume_after(self, session: Session, key: CheckpointKey) -> int | None:
        """agg_id evaluation resumes after; None means from the beginning."""
        row = self.get(session, key)
        return None if row is None else row.last_evaluated_agg_id

    def acquire(self, session: Session, key: CheckpointKey) -> int:
        """Take ownership of a path, raising its generation. Returns it.

        First-acquisition race: two workers acquiring a path with no row
        yet must not collide on the unique key.  The insert therefore
        conflicts-do-nothing; the loser of the race then locks the
        winner's row (waiting for its transaction on PostgreSQL) and
        increments it, so the two tokens are 1 and 2, never one shared
        token and never a unique-violation escaping to the caller.
        """
        key = key.normalized()
        row = self._row(session, key, lock=True)
        if row is not None:
            row.generation += 1
            row.updated_at = datetime.now(timezone.utc)
            session.flush()
            return row.generation
        if self._insert_first(session, key):
            return 1
        # Lost the first-insert race: the row now exists (possibly in a
        # transaction that just committed); lock and take the next token.
        session.expire_all()
        row = self._row(session, key, lock=True)
        if row is None:  # pragma: no cover - conflict implies a row
            raise RuntimeError("checkpoint row vanished after insert conflict")
        row.generation += 1
        row.updated_at = datetime.now(timezone.utc)
        session.flush()
        return row.generation

    @staticmethod
    def _insert_first(session: Session, key: CheckpointKey) -> bool:
        """Insert generation 1 iff absent; True when this caller created it."""
        values = dict(venue=key.venue, market=key.market, symbol=key.symbol,
                      generation=1, updated_at=datetime.now(timezone.utc))
        dialect = session.bind.dialect.name if session.bind is not None else ""
        if dialect in ("postgresql", "sqlite"):
            if dialect == "postgresql":
                from sqlalchemy.dialects.postgresql import insert
            else:
                from sqlalchemy.dialects.sqlite import insert
            stmt = (
                insert(EvaluationCheckpoint)
                .values(**values)
                .on_conflict_do_nothing(
                    index_elements=["venue", "market", "symbol"])
                .returning(EvaluationCheckpoint.id)
            )
            created = session.execute(stmt).scalar_one_or_none()
            session.flush()
            return created is not None
        try:
            with session.begin_nested():
                session.add(EvaluationCheckpoint(**values))
                session.flush()
            return True
        except IntegrityError:
            return False

    def verify_generation(self, session: Session, key: CheckpointKey,
                          generation) -> int:
        """Fence check inside the caller's result-saving transaction.

        Locks the checkpoint row (``SELECT ... FOR UPDATE`` on
        PostgreSQL; the lock is held until the caller commits or rolls
        back, serializing any ownership transfer against this commit)
        and verifies the worker's generation is still the exact
        current one under that lock, before any result row is staged.
        A stale, future or never-acquired generation raises
        ``StaleGenerationError`` so the whole transaction is rejected
        with no partial effect.  Returns the verified generation."""
        key = key.normalized()
        row = self._row(session, key, lock=True)
        current = None if row is None else row.generation
        if type(generation) is not int or current != generation:
            raise StaleGenerationError(key, generation, current)
        return current

    def verified_interval_fingerprint(self, session, key, *, start, end, batch_seq):
        """Public recomputation used by the wired flusher before advance."""
        return self._verified_interval_fingerprint(
            session, key.normalized(), start=start, end=end, batch_seq=batch_seq)

    def _verified_interval_fingerprint(
            self, session: Session, key: CheckpointKey, *,
            start: int, end: int, batch_seq) -> str | None:
        """Recompute the interval fingerprint from the phase-1 batch, or
        None when the batch does not verify: no head for this scope, the
        interval escapes the head's range, a row or the head fingerprint
        does not recompute, or the rows leave an agg id in the interval
        uncovered (a marker must never claim an unevidenced id)."""
        if type(batch_seq) is not int or batch_seq <= 0:
            return None
        head = session.execute(
            select(MarketEventBatchHead).where(
                MarketEventBatchHead.venue == key.venue,
                MarketEventBatchHead.market == key.market,
                MarketEventBatchHead.symbol == key.symbol,
                MarketEventBatchHead.batch_seq == batch_seq,
            )).scalar_one_or_none()
        if head is None or start < head.id_min or end > head.id_max:
            return None
        rows = _batch_rows(session, key, batch_seq)
        if len(rows) != head.event_count:
            return None
        for row in rows:
            if _row_event(row).fingerprint() != row.fingerprint:
                return None
        if batch_fingerprint(
                scope=key.scope, batch_seq=head.batch_seq,
                id_min=head.id_min, id_max=head.id_max,
                event_fingerprints=[r.fingerprint for r in rows],
                prev_fingerprint=head.prev_fingerprint) != head.fingerprint:
            return None
        covering = [r for r in rows
                    if _row_interval(r)[0] <= end and _row_interval(r)[1] >= start]
        cursor = start
        for row in sorted(covering, key=lambda r: _row_interval(r)[0]):
            row_start, row_end = _row_interval(row)
            if row_start > cursor:
                return None  # uncovered agg id inside the interval
            cursor = max(cursor, row_end + 1)
            if cursor > end:
                break
        if cursor <= end:
            return None
        return interval_fingerprint(
            key, start=start, end=end, batch_seq=batch_seq,
            head_fingerprint=head.fingerprint,
            row_fingerprints=[r.fingerprint for r in covering])

    def _verified_chain_segment(
            self, session: Session, key: CheckpointKey, *,
            from_batch_seq, to_batch_seq,
            trusted_through_batch_seq=None,
            trusted_event_total=None) -> bool:
        """Verify-before-use over the chain segment ending at the
        candidate batch: every existing head from the checkpoint's
        recorded batch (exclusive) to the candidate recomputes from
        its rows, consecutive heads link by prev_fingerprint, and
        the scope tail anchor names an existing, matching batch
        covering every head: a missing anchor row over existing
        heads, or a head beyond the anchored tail, is unverified
        unanchored data.  A missing candidate or a broken link is
        likewise unverified -- the marker never advances over it."""
        if type(to_batch_seq) is not int or to_batch_seq <= 0:
            return False
        from capitalguard.application.services.event_log_shadow import (
            tail_anchor_problems_bounded)
        problems, _anchored = tail_anchor_problems_bounded(
            session, key.scope,
            trusted_through_batch_seq=trusted_through_batch_seq,
            trusted_event_total=trusted_event_total)
        if problems:
            return False
        start_seq = 1 if type(from_batch_seq) is not int \
            else from_batch_seq + 1
        # Only the segment verifies: the head before it (prev link)
        # plus paged heads inside it; settled history never loads.
        previous = session.execute(
            select(MarketEventBatchHead).where(
                MarketEventBatchHead.venue == key.venue,
                MarketEventBatchHead.market == key.market,
                MarketEventBatchHead.symbol == key.symbol,
                MarketEventBatchHead.batch_seq < start_seq)
            .order_by(MarketEventBatchHead.batch_seq.desc())
            .limit(1)).scalar_one_or_none()
        seen_candidate = False
        for head in _head_pages(
                session, key, after_seq=start_seq - 1,
                through_seq=to_batch_seq):
            seen_candidate = seen_candidate \
                or head.batch_seq == to_batch_seq
            seq = head.batch_seq
            # Prev-link: each head in the segment must name the
            # previous existing head's fingerprint (the first head
            # of a scope names "").  A deleted intermediate batch
            # breaks this link, and the tail anchor's event total
            # independently counts it.
            expected_prev = previous.fingerprint if previous else ""
            if head.prev_fingerprint != expected_prev:
                return False
            rows = _batch_rows(session, key, seq)
            if len(rows) != head.event_count:
                return False
            for row in rows:
                if _row_event(row).fingerprint() != row.fingerprint:
                    return False
            if batch_fingerprint(
                    scope=key.scope, batch_seq=head.batch_seq,
                    id_min=head.id_min, id_max=head.id_max,
                    event_fingerprints=[r.fingerprint for r in rows],
                    prev_fingerprint=head.prev_fingerprint) \
                    != head.fingerprint:
                return False
            previous = head
        return seen_candidate

    def verified_recovery_plan(
            self, session: Session, key: CheckpointKey, *,
            frontier_agg_id=None, max_intervals=None,
            trusted_through_batch_seq=None,
            trusted_event_total=None) -> RecoveryPlan:
        """Restart/recovery entry: the verified contiguous intervals
        still unevaluated after the checkpoint, in true event order.

        Walks batch heads after the recorded batch, verifying each
        head (rows, fingerprint, prev link, tail anchor) before
        including it; stops at the first gap, unverified batch or
        frontier bound and names the reason.  Unanchored data --
        heads with no anchor row (``tail_anchor_missing``) or
        beyond the anchored tail (``unanchored_tail_batch``) --
        hands out no interval at all until adopted/verified, so a
        truncated unanchored tail is never consumed as a shorter
        valid chain.  Already-recorded intervals are excluded, so
        a restart replays only what was never durably evaluated --
        no loss, no skip, no repeat.

        Single bounded pass: the anchor checks by aggregate, heads
        after the recorded batch page by cursor (settled history
        never loads), and each candidate batch's rows verify
        exactly once.  The former
        per-head segment re-verification reloaded every head, the
        anchor and the batch rows several times per batch -- on a
        remote database that is thousands of round trips at boot,
        which kept the resumer (and therefore ready) from ever
        completing on the live scope set (2027-01-01).  Semantics
        are unchanged: no interval is handed out unverified.
        ``max_intervals`` bounds the walk for callers that stop at
        the first interval anyway (boot with no evaluator): the
        first interval still verifies in full before it is named.
        """
        key = key.normalized()
        row = self._row(session, key, lock=False)
        last = None if row is None else row.last_evaluated_agg_id
        recorded_batch = None if row is None else row.batch_seq
        from capitalguard.application.services.event_log_shadow import (
            tail_anchor_problems_bounded)
        problems, anchored = tail_anchor_problems_bounded(
            session, key.scope,
            trusted_through_batch_seq=trusted_through_batch_seq,
            trusted_event_total=trusted_event_total)
        if problems:
            return RecoveryPlan(key, last, (), problems[0], anchored)
        intervals = []
        cursor = last
        blocked = None
        previous = None
        if recorded_batch is not None:
            previous = session.execute(
                select(MarketEventBatchHead).where(
                    MarketEventBatchHead.venue == key.venue,
                    MarketEventBatchHead.market == key.market,
                    MarketEventBatchHead.symbol == key.symbol,
                    MarketEventBatchHead.batch_seq <= recorded_batch)
                .order_by(MarketEventBatchHead.batch_seq.desc())
                .limit(1)).scalar_one_or_none()
        seen_rows = 0
        for head in _head_pages(
                session, key, after_seq=recorded_batch or 0):
            if cursor is not None and head.id_max <= cursor:
                blocked = f"late_refill_batch:{head.batch_seq}"
                break
            if frontier_agg_id is not None \
                    and head.id_max > frontier_agg_id:
                blocked = "awaiting_frontier"
                break
            start = head.id_min if cursor is None else cursor + 1
            if head.id_min > start:
                blocked = AdvanceOutcome.GAP.value
                break
            # Verify this batch once: prev link to the previous
            # existing head (a deleted intermediate batch breaks
            # it), row count, every row fingerprint, the head
            # fingerprint, and coverage of [start, id_max].
            expected_prev = previous.fingerprint if previous else ""
            verified = head.prev_fingerprint == expected_prev
            rows = []
            if verified:
                rows = _batch_rows(session, key, head.batch_seq)
                verified = len(rows) == head.event_count
            if verified:
                for log_row in rows:
                    seen_rows += 1
                    if seen_rows % 1000 == 0:
                        # Cooperative yield beside the API loop.
                        time.sleep(0.005)
                    if _row_event(log_row).fingerprint() \
                            != log_row.fingerprint:
                        verified = False
                        break
            if verified and batch_fingerprint(
                    scope=key.scope, batch_seq=head.batch_seq,
                    id_min=head.id_min, id_max=head.id_max,
                    event_fingerprints=[r.fingerprint for r in rows],
                    prev_fingerprint=head.prev_fingerprint) \
                    != head.fingerprint:
                verified = False
            if verified:
                cover_cursor = start
                for log_row in sorted(
                        rows, key=lambda r: _row_interval(r)[0]):
                    row_start, row_end = _row_interval(log_row)
                    if row_end < start or row_start > head.id_max:
                        continue
                    if row_start > cover_cursor:
                        verified = False
                        break
                    cover_cursor = max(cover_cursor, row_end + 1)
                    if cover_cursor > head.id_max:
                        break
                if cover_cursor <= head.id_max:
                    verified = False
            if not verified:
                blocked = AdvanceOutcome.UNVERIFIED_BATCH.value
                break
            intervals.append(RecoveryInterval(
                head.batch_seq, start, head.id_max))
            cursor = head.id_max
            previous = head
            if max_intervals is not None \
                    and len(intervals) >= max_intervals:
                break
        if blocked is None and not intervals:
            blocked = "awaiting_batch"
        return RecoveryPlan(key, last, tuple(intervals), blocked,
                            anchored)

    def advance(
        self,
        session: Session,
        key: CheckpointKey,
        *,
        interval_start_agg_id: int,
        interval_end_agg_id: int,
        batch_seq: int | None,
        interval_fingerprint: str,
        generation: int,
    ) -> AdvanceResult:
        key = key.normalized()
        if type(interval_start_agg_id) is not int \
                or type(interval_end_agg_id) is not int \
                or interval_end_agg_id < interval_start_agg_id:
            return AdvanceResult(AdvanceOutcome.INVALID_INTERVAL, None, None)
        row = self._row(session, key, lock=True)
        if row is None:
            # Ownership is acquired explicitly; advance never creates it
            # (that implicit create was the first-concurrency collision).
            return AdvanceResult(AdvanceOutcome.NOT_ACQUIRED, None, None)
        if generation != row.generation:
            # Exact token only: a future generation is as invalid as a
            # stale one -- it was never issued to this caller.
            return AdvanceResult(
                AdvanceOutcome.STALE_GENERATION,
                row.last_evaluated_agg_id, row.generation)
        last = row.last_evaluated_agg_id
        if last is not None and interval_end_agg_id == last:
            # Idempotent identity is start+end+batch+fingerprint: any
            # difference at the recorded end is a named conflict before
            # batch verification (the phase-1 log cannot even hold a
            # second copy of the end id under another batch).
            if row.interval_start_agg_id != interval_start_agg_id \
                    or row.batch_seq != batch_seq \
                    or row.interval_fingerprint != interval_fingerprint:
                return AdvanceResult(
                    AdvanceOutcome.CONFLICT, last, row.generation)
        verified = self._verified_interval_fingerprint(
            session, key, start=interval_start_agg_id,
            end=interval_end_agg_id, batch_seq=batch_seq)
        if verified is None:
            return AdvanceResult(
                AdvanceOutcome.UNVERIFIED_BATCH,
                row.last_evaluated_agg_id, row.generation)
        if verified != interval_fingerprint:
            return AdvanceResult(
                AdvanceOutcome.CONFLICT,
                row.last_evaluated_agg_id, row.generation)
        # Verify-before-use: the chain segment from the recorded
        # batch to this candidate, and the tail anchor, must verify
        # before the marker moves -- a tampered/deleted batch or a
        # deleted anchored tail stops this path named, never chosen
        # silently.  Idempotent replay of the recorded interval is
        # exempt: it moves nothing and writes no effect.
        if not (last is not None and interval_end_agg_id == last) \
                and not self._verified_chain_segment(
                    session, key, from_batch_seq=row.batch_seq,
                    to_batch_seq=batch_seq):
            return AdvanceResult(
                AdvanceOutcome.UNVERIFIED_BATCH,
                row.last_evaluated_agg_id, row.generation)
        if last is not None:
            if interval_end_agg_id == last:
                return AdvanceResult(
                    AdvanceOutcome.ALREADY_RECORDED, last, row.generation)
            if interval_end_agg_id < last \
                    or interval_start_agg_id <= last:
                return AdvanceResult(
                    AdvanceOutcome.CONFLICT, last, row.generation)
            if interval_start_agg_id != last + 1:
                return AdvanceResult(
                    AdvanceOutcome.GAP, last, row.generation)
        row.interval_start_agg_id = interval_start_agg_id
        row.last_evaluated_agg_id = interval_end_agg_id
        row.batch_seq = batch_seq
        row.interval_fingerprint = interval_fingerprint
        row.updated_at = datetime.now(timezone.utc)
        session.flush()
        return AdvanceResult(
            AdvanceOutcome.ADVANCED, interval_end_agg_id, row.generation)


    def advance_with_deposit(self, session, key, *, result_writer=None,
                             financially_committed: bool = False,
                             outbox_intent_keys=(),
                             no_transition: bool = False,
                             **kwargs) -> AdvanceResult:
        """Advance + interval result deposit in ONE transaction.

        ``result_writer(session)`` links/deposits the interval's
        actual result/action rows in this same session and returns
        ``(result_count, result_fingerprint)``; it runs only when
        the marker advances, before the deposit row is added, so
        caller commit/rollback keeps or drops result linkage,
        deposit and marker together.  Without a result writer the
        advance is refused whole: a metadata-only deposit in a
        separate transaction from the result rows is exactly the
        split this contract forbids, so it is never silently
        allowed.  A replay of an already recorded interval writes
        no result and deposits nothing twice (unique path+end).

        The five progress points move in the same transaction
        (final audit section 5.1): Received/Persisted coverage for
        the verified batch, then Evaluated, then Financially
        committed only when the caller declares proof
        (``financially_committed`` with outbox intent keys committed
        in this session, or a proven no-transition interval).
        Without that declaration the financial bound stays behind
        with a named hole for boot reconciliation -- never assumed
        from the deposit alone.
        """
        if result_writer is None:
            row = self._row(session, key.normalized(), lock=False)
            return AdvanceResult(
                AdvanceOutcome.RESULT_WRITER_REQUIRED,
                None if row is None else row.last_evaluated_agg_id,
                None if row is None else row.generation)
        result = self.advance(session, key, **kwargs)
        if result.outcome is AdvanceOutcome.ADVANCED:
            result_count, result_fingerprint = result_writer(session)
            k = key.normalized()
            session.add(EvaluationIntervalDeposit(
                venue=k.venue, market=k.market, symbol=k.symbol,
                interval_start_agg_id=kwargs["interval_start_agg_id"],
                interval_end_agg_id=kwargs["interval_end_agg_id"],
                batch_seq=kwargs["batch_seq"],
                interval_fingerprint=kwargs["interval_fingerprint"],
                generation=kwargs["generation"],
                result_count=int(result_count),
                result_fingerprint=result_fingerprint))
            session.flush()
            # Five progress points in this same transaction: the
            # batch was just verified by advance() (chain segment +
            # tail anchor), so its receipts/persisted coverage fold
            # in under that verification, then Evaluated, then
            # Financially committed only on declared proof.
            from capitalguard.application.services.progress_checkpoints \
                import ProgressCheckpointStore, ProgressPoint
            progress = ProgressCheckpointStore()
            # A scope evaluated before progress rows existed has
            # its marker beyond received coverage; repairing its
            # legacy receipts here (named, same transaction) keeps
            # the live advance path working after upgrade instead
            # of failing ordering on every flush until a boot
            # resumer happens to run.
            progress.ensure_receipts_for_advance(
                session, k, batch_seq=kwargs["batch_seq"],
                start=kwargs["interval_start_agg_id"],
                end=kwargs["interval_end_agg_id"])
            _state, problems = progress.sync_persisted(
                session, k,
                verified_through_batch_seq=kwargs["batch_seq"])
            if problems:
                raise ValueError(
                    "progress_persisted_blocked:" + ";".join(problems))
            evaluated_bound = progress.snapshot(session, k).bound(
                ProgressPoint.EVALUATED)
            if evaluated_bound is None or evaluated_bound \
                    < kwargs["interval_start_agg_id"] - 1:
                # Pre-progress deposits left an evaluated hole
                # below this interval: fold the committed deposits
                # (this interval's deposit included) so the bound
                # agrees with the marker instead of stranding at
                # origin-1 with a permanent mismatch violation.
                state = progress.backfill_evaluated_from_deposits(
                    session, k)
                if state is None or state.contiguous_bound is None \
                        or state.contiguous_bound \
                        < kwargs["interval_end_agg_id"]:
                    raise ValueError(
                        "progress_evaluated_blocked:"
                        f"{kwargs['interval_start_agg_id']}-"
                        f"{kwargs['interval_end_agg_id']}")
            else:
                progress.mark_evaluated(
                    session, k,
                    start=kwargs["interval_start_agg_id"],
                    end=kwargs["interval_end_agg_id"],
                    generation=kwargs["generation"])
            if financially_committed:
                progress.mark_financially_committed(
                    session, k,
                    start=kwargs["interval_start_agg_id"],
                    end=kwargs["interval_end_agg_id"],
                    generation=kwargs["generation"],
                    outbox_intent_keys=tuple(outbox_intent_keys),
                    no_transition=no_transition)
        return result


def canonical_payload(payload) -> str:
    """Canonical JSON for a result payload (stable across retries)."""
    return json.dumps(payload or {}, sort_keys=True, default=str,
                      separators=(",", ":"))


def result_fingerprint(key: CheckpointKey, *, agg_start: int, agg_end: int,
                       transition_key: str, subject_type: str,
                       subject_id, event_id, action: str,
                       result_status, payload_json: str) -> str:
    canonical = "|".join([
        key.venue, key.market, key.symbol, str(agg_start), str(agg_end),
        transition_key, subject_type, str(subject_id), str(event_id),
        action, str(result_status), payload_json])
    return hashlib.sha256(canonical.encode()).hexdigest()


def stage_result_rows(session: Session, key: CheckpointKey, *,
                      agg_start: int, agg_end: int,
                      transitions: list, generation) -> list:
    """Stage one actual result row per transition in ``session``.

    Called inside the lifecycle transaction itself, so each result
    row commits or rolls back with the financial event it names --
    a process crash after that commit loses no result, and replay
    links the durable row instead of re-issuing the transition.
    The worker ``generation`` is verified first, under the
    checkpoint row lock in this same session (blueprint 3.3): a
    stale worker raises ``StaleGenerationError`` before any result
    row is staged and its whole transaction rolls back, instead of
    committing a result that a later checkpoint transaction would
    only then fence.  Each row records the verified generation.
    Idempotent per transition identity: re-staging the identical
    transition (ambiguous commit retried, or replay by the new
    owner) returns the existing row with its original generation;
    the same identity with different content is a named conflict,
    never silently chosen.  Only flushes; the caller commits.
    """
    key = key.normalized()
    EvaluationCheckpointStore().verify_generation(
        session, key, generation)
    rows = []
    for transition in transitions:
        payload_json = canonical_payload(transition.get("payload"))
        fingerprint = result_fingerprint(
            key, agg_start=agg_start, agg_end=agg_end,
            transition_key=transition["transition_key"],
            subject_type=transition["subject_type"],
            subject_id=transition.get("subject_id"),
            event_id=transition.get("event_id"),
            action=transition["action"],
            result_status=transition.get("result_status"),
            payload_json=payload_json)
        existing = session.execute(
            select(EvaluationResult).where(
                EvaluationResult.venue == key.venue,
                EvaluationResult.market == key.market,
                EvaluationResult.symbol == key.symbol,
                EvaluationResult.transition_key
                == transition["transition_key"],
            )).scalar_one_or_none()
        if existing is not None:
            if existing.fingerprint != fingerprint:
                raise ValueError(
                    "evaluation_result_conflict:"
                    + transition["transition_key"])
            rows.append(existing)
            continue
        row = EvaluationResult(
            venue=key.venue, market=key.market, symbol=key.symbol,
            agg_start=agg_start, agg_end=agg_end,
            transition_key=transition["transition_key"],
            subject_type=transition["subject_type"],
            subject_id=transition.get("subject_id"),
            event_id=transition.get("event_id"),
            action=transition["action"],
            result_status=transition.get("result_status"),
            payload_json=payload_json, fingerprint=fingerprint,
            generation=generation)
        session.add(row)
        rows.append(row)
    session.flush()
    return rows
