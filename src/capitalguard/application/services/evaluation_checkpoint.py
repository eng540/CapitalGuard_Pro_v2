"""Durable evaluation checkpoints and restart resume (architecture phase 2).

The checkpoint is the single resume point per (venue, market, symbol)
path.  Rules, from the approved blueprint (sections 3.3, 6.4 phase 2,
6.5 continuity tests 4-7):

* The marker advances only over a contiguous evaluated interval: the
  first interval on a path sets the baseline, every later interval must
  start exactly at ``last_evaluated_agg_id + 1``.  A gap never moves the
  marker and is reported, never skipped.
* Re-advancing the identical interval (same end, same fingerprint) is
  idempotent: a crash between evaluation and marker commit replays the
  interval with no second financial effect and the marker moves once.
* The same end with a different fingerprint is a conflict: rejected and
  reported, never silently chosen.
* Ownership is fenced by a monotonic generation.  ``acquire`` raises the
  generation on every ownership transfer; an advance carrying an older
  generation is rejected whole, so a frozen worker that wakes after a
  transfer cannot move the marker or overwrite the current owner's
  progress.  The row is locked ``SELECT ... FOR UPDATE`` inside the
  caller's transaction where the dialect supports it, serialising a
  transfer against an in-flight advance.

Transaction ownership: this service only flushes.  The caller commits the
checkpoint advance in the same transaction as the interval's results, so
results and marker are durable together or not at all.  No lifecycle rule
is read or changed here; this is progress bookkeeping only.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from sqlalchemy import select
from sqlalchemy.orm import Session

from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
    EvaluationCheckpoint,
)


@dataclass(frozen=True)
class CheckpointKey:
    venue: str
    market: str
    symbol: str

    def normalized(self) -> "CheckpointKey":
        return CheckpointKey(
            venue=self.venue.strip().lower(),
            market=self.market.strip().lower(),
            symbol=self.symbol.strip().upper(),
        )


class AdvanceOutcome(Enum):
    ADVANCED = "advanced"
    ALREADY_RECORDED = "already_recorded"
    GAP = "gap"
    CONFLICT = "conflict"
    STALE_GENERATION = "stale_generation"
    INVALID_INTERVAL = "invalid_interval"


@dataclass(frozen=True)
class AdvanceResult:
    outcome: AdvanceOutcome
    last_evaluated_agg_id: int | None
    generation: int | None


class EvaluationCheckpointStore:
    """Checkpoint reads/writes against a caller-owned session."""

    def _row(self, session: Session, key: CheckpointKey, *, lock: bool):
        stmt = select(EvaluationCheckpoint).where(
            EvaluationCheckpoint.venue == key.venue,
            EvaluationCheckpoint.market == key.market,
            EvaluationCheckpoint.symbol == key.symbol,
        )
        if lock and session.bind is not None and session.bind.dialect.name == "postgresql":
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

        The first acquisition creates the row at generation 1; every
        later transfer increments it, fencing out the previous owner.
        """
        key = key.normalized()
        row = self._row(session, key, lock=True)
        if row is None:
            row = EvaluationCheckpoint(
                venue=key.venue, market=key.market, symbol=key.symbol, generation=1
            )
            session.add(row)
        else:
            row.generation += 1
        session.flush()
        return row.generation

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
        if interval_end_agg_id < interval_start_agg_id:
            return AdvanceResult(AdvanceOutcome.INVALID_INTERVAL, None, None)
        row = self._row(session, key, lock=True)
        if row is None:
            row = EvaluationCheckpoint(
                venue=key.venue, market=key.market, symbol=key.symbol,
                generation=generation,
            )
            session.add(row)
            session.flush()
        if generation < row.generation:
            return AdvanceResult(
                AdvanceOutcome.STALE_GENERATION,
                row.last_evaluated_agg_id,
                row.generation,
            )
        last = row.last_evaluated_agg_id
        if last is not None:
            if interval_end_agg_id == last and interval_fingerprint == row.interval_fingerprint:
                return AdvanceResult(AdvanceOutcome.ALREADY_RECORDED, last, row.generation)
            if interval_end_agg_id == last:
                return AdvanceResult(AdvanceOutcome.CONFLICT, last, row.generation)
            if interval_start_agg_id != last + 1:
                return AdvanceResult(AdvanceOutcome.GAP, last, row.generation)
        row.last_evaluated_agg_id = interval_end_agg_id
        row.batch_seq = batch_seq
        row.interval_fingerprint = interval_fingerprint
        row.generation = max(row.generation, generation)
        session.flush()
        return AdvanceResult(AdvanceOutcome.ADVANCED, interval_end_agg_id, row.generation)
