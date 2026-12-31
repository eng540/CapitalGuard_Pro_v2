"""Durable evaluation checkpoint per market path (architecture phase 2).

One row per (venue, market, symbol) path recording how far deterministic
evaluation has provably progressed through the durable event log: the last
evaluated agg_id, the event-log batch that carried it, the fingerprint of
the evaluated interval, and the ownership generation that wrote it.

The marker is the resume point after a restart: evaluation restarts after
``last_evaluated_agg_id`` and never replays an interval the marker has
already covered.  It advances only over a contiguous evaluated interval,
in the same transaction as the results of that interval (the service
flushes; the caller commits), so a crash either keeps both or neither.
"""

from datetime import datetime, timezone

from sqlalchemy import BigInteger, Column, DateTime, Integer, String, UniqueConstraint

from .base import Base


class EvaluationCheckpoint(Base):
    __tablename__ = "evaluation_checkpoints"
    __table_args__ = (
        UniqueConstraint(
            "venue",
            "market",
            "symbol",
            name="uq_evaluation_checkpoint_path",
        ),
    )

    id = Column(Integer, primary_key=True)
    venue = Column(String(32), nullable=False)
    market = Column(String(16), nullable=False)
    symbol = Column(String(32), nullable=False)
    # Start of the last evaluated interval: idempotent replay must match
    # start, end, batch and fingerprint, not the end alone.
    interval_start_agg_id = Column(BigInteger, nullable=True)
    # Last agg_id whose evaluation is durably recorded; NULL before the
    # first proven interval on this path.
    last_evaluated_agg_id = Column(BigInteger, nullable=True)
    # Event-log batch_seq that carried the last evaluated interval.
    batch_seq = Column(BigInteger, nullable=True)
    # SHA-256 fingerprint of the last evaluated interval (canonical form
    # owned by the event-log contract, phase 1).
    interval_fingerprint = Column(String(64), nullable=True)
    # Monotonic ownership generation (fencing token): every ownership
    # transfer raises it and it is never reused, so a stale worker's
    # late advance is rejected instead of moving the marker backwards.
    generation = Column(BigInteger, nullable=False, default=1, server_default="1")
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


class EvaluationIntervalDeposit(Base):
    """Durable deposit of one evaluated interval, written in the SAME
    transaction as the checkpoint advance that covers it: either both
    commit or neither does, so the marker can never claim an interval
    whose deposit rolled back (atomic deposit contract)."""

    __tablename__ = "evaluation_interval_deposits"
    __table_args__ = (
        UniqueConstraint(
            "venue", "market", "symbol", "interval_end_agg_id",
            name="uq_evaluation_deposit_path_end",
        ),
    )

    id = Column(Integer, primary_key=True)
    venue = Column(String(32), nullable=False)
    market = Column(String(16), nullable=False)
    symbol = Column(String(32), nullable=False)
    interval_start_agg_id = Column(BigInteger, nullable=False)
    interval_end_agg_id = Column(BigInteger, nullable=False)
    batch_seq = Column(BigInteger, nullable=False)
    interval_fingerprint = Column(String(64), nullable=False)
    generation = Column(BigInteger, nullable=False)
    # The interval's actual effect writes, deposited in this same
    # transaction by the caller's effect writer: how many effect rows
    # it wrote and their fingerprint.  A deposit with no effect
    # writer is refused by the store, never metadata alone.
    effect_count = Column(BigInteger, nullable=False, default=0,
                          server_default="0")
    effect_fingerprint = Column(String(64), nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(timezone.utc))


class EvaluationEffect(Base):
    """One actual AlertService evaluation effect, deposited by the
    production effect writer in the SAME transaction as the checkpoint
    advance covering its agg interval.  ``kind`` is ``evaluated`` for a
    completed disposition with no lifecycle write, or
    ``lifecycle_commit`` when the tick's evaluation committed a
    lifecycle mutation for this path (noted by the lifecycle service
    right after its commit).  Unique per path+interval+kind so a
    replayed deposit never duplicates an effect row."""

    __tablename__ = "evaluation_effects"
    __table_args__ = (
        UniqueConstraint(
            "venue", "market", "symbol", "agg_start", "agg_end", "kind",
            name="uq_evaluation_effect_path_interval_kind",
        ),
    )

    id = Column(Integer, primary_key=True)
    venue = Column(String(32), nullable=False)
    market = Column(String(16), nullable=False)
    symbol = Column(String(32), nullable=False)
    agg_start = Column(BigInteger, nullable=False)
    agg_end = Column(BigInteger, nullable=False)
    kind = Column(String(32), nullable=False)
    fingerprint = Column(String(64), nullable=False)
    created_at = Column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(timezone.utc))
