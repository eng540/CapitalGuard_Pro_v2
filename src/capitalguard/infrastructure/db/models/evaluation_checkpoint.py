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

from sqlalchemy import (
    BigInteger, Column, DateTime, Index, Integer, String, Text,
    UniqueConstraint)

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
        Index("ix_evaluation_deposit_scope_start",
              "venue", "market", "symbol", "interval_start_agg_id"),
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
    # The interval's actual result/action rows linked in this same
    # transaction by the caller's result writer: how many result rows
    # it linked and their fingerprint.  A deposit with no result
    # writer is refused by the store, never metadata alone.
    result_count = Column(BigInteger, nullable=False, default=0,
                          server_default="0")
    result_fingerprint = Column(String(64), nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(timezone.utc))


class EvaluationResult(Base):
    """One actual evaluation result/action row -- never a merged receipt.

    A lifecycle transition stages its own row inside the lifecycle
    transaction itself (same session, same commit as the financial
    event row it names), one row per transition: two transitions in
    one tick are two rows with distinct subject/event identities, so
    nothing is merged into a per-path receipt.  An evaluated interval
    with no transition deposits one ``evaluated`` action row in the
    checkpoint transaction.  ``checkpoint_batch_seq`` is stamped in
    the same transaction that advances the marker over the row, so
    marker and result linkage commit or roll back together; a row
    staged by a lifecycle commit that then crashes the process is
    already durable and is linked on replay without re-issuing the
    transition.  Unique per path+transition_key so an ambiguous
    commit retried later deposits nothing twice."""

    __tablename__ = "evaluation_results"
    __table_args__ = (
        UniqueConstraint(
            "venue", "market", "symbol", "transition_key",
            name="uq_evaluation_result_path_transition",
        ),
    )

    id = Column(Integer, primary_key=True)
    venue = Column(String(32), nullable=False)
    market = Column(String(16), nullable=False)
    symbol = Column(String(32), nullable=False)
    agg_start = Column(BigInteger, nullable=False)
    agg_end = Column(BigInteger, nullable=False)
    # Stable identity of this one transition/action, e.g.
    # ``recommendation_event:123`` or ``evaluated:100-199``.
    transition_key = Column(String(96), nullable=False)
    subject_type = Column(String(32), nullable=False)
    subject_id = Column(BigInteger, nullable=True)
    event_id = Column(BigInteger, nullable=True)
    action = Column(String(64), nullable=False)
    result_status = Column(String(64), nullable=True)
    payload_json = Column(Text, nullable=False, default="{}",
                          server_default="{}")
    fingerprint = Column(String(64), nullable=False)
    # Ownership generation of the worker that wrote this row, verified
    # under the checkpoint row lock inside the result transaction
    # itself (blueprint 3.3): a stale worker's transaction is rejected
    # whole before any result row lands, so every durable row names
    # the generation that was current when it committed.
    generation = Column(BigInteger, nullable=False)
    checkpoint_batch_seq = Column(BigInteger, nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(timezone.utc))
