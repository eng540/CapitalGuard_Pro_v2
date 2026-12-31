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

Transaction ownership: this service only flushes.  The caller commits the
checkpoint advance in the same transaction as the interval's results, so
results and marker are durable together or not at all.  No lifecycle rule
is read or changed here; this is progress bookkeeping only.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from capitalguard.domain.market_event import MarketEvent, batch_fingerprint
from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
    EvaluationCheckpoint, EvaluationIntervalDeposit,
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
    EFFECT_WRITER_REQUIRED = "effect_writer_required"


@dataclass(frozen=True)
class AdvanceResult:
    outcome: AdvanceOutcome
    last_evaluated_agg_id: int | None
    generation: int | None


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
        rows = session.execute(
            select(MarketEventLog).where(
                MarketEventLog.venue == key.venue,
                MarketEventLog.market == key.market,
                MarketEventLog.symbol == key.symbol,
                MarketEventLog.batch_seq == batch_seq,
            ).order_by(MarketEventLog.position)).scalars().all()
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


    def advance_with_deposit(self, session, key, *, effect_writer=None,
                             **kwargs) -> AdvanceResult:
        """Advance + interval effect deposit in ONE transaction.

        ``effect_writer(session)`` writes the interval's actual
        effect rows in this same session and returns
        ``(effect_count, effect_fingerprint)``; it runs only when
        the marker advances, before the deposit row is added, so
        caller commit/rollback keeps or drops effects, deposit and
        marker together.  Without an effect writer the advance is
        refused whole: a metadata-only deposit in a separate
        transaction from the effect writes is exactly the split
        this contract forbids, so it is never silently allowed.
        A replay of an already recorded interval writes no effect
        and deposits nothing twice (unique path+end).
        """
        if effect_writer is None:
            row = self._row(session, key.normalized(), lock=False)
            return AdvanceResult(
                AdvanceOutcome.EFFECT_WRITER_REQUIRED,
                None if row is None else row.last_evaluated_agg_id,
                None if row is None else row.generation)
        result = self.advance(session, key, **kwargs)
        if result.outcome is AdvanceOutcome.ADVANCED:
            effect_count, effect_fingerprint = effect_writer(session)
            k = key.normalized()
            session.add(EvaluationIntervalDeposit(
                venue=k.venue, market=k.market, symbol=k.symbol,
                interval_start_agg_id=kwargs["interval_start_agg_id"],
                interval_end_agg_id=kwargs["interval_end_agg_id"],
                batch_seq=kwargs["batch_seq"],
                interval_fingerprint=kwargs["interval_fingerprint"],
                generation=kwargs["generation"],
                effect_count=int(effect_count),
                effect_fingerprint=effect_fingerprint))
            session.flush()
        return result
