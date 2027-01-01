"""Five progress checkpoints per market path (final architecture audit
2026-12-31, section 5.1): Received / Persisted / Evaluated /
Financially committed / Evidence complete.

Each point is a *contiguous bound*, never the largest agg_id seen:
``contiguous_bound`` is the largest N such that every agg_id in
``[origin_agg_id, N]`` is covered, and uncovered intervals above the
bound are named holes (``holes_json``), not silent skips.
``max_seen_agg_id`` is recorded only so a hole can be named against
what was seen; it is never progress.

The authoritative evidence stays where it already lives -- the event
log + tail anchor (Persisted), evaluation checkpoints + interval
deposits + result rows (Evaluated / Financially committed) -- this
table is the unified progress bookkeeping over it, built on the
existing checkpoint/event-log contract, not a parallel system.
Received gets its own durable receipt table (a memory-only intake
counter is a metric, not progress), and Evidence complete gets the
archive manifest table of section 5.2 (PENDING -> COMMITTED only
after the object is complete and read back verified; ORPHAN /
MISSING_INCIDENT are named, never silently dropped).
"""

from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger, Column, DateTime, Index, Integer, String, Text,
    UniqueConstraint)

from .base import Base


class PathProgressCheckpoint(Base):
    __tablename__ = "path_progress_checkpoints"
    __table_args__ = (
        UniqueConstraint(
            "venue", "market", "symbol", "point",
            name="uq_path_progress_scope_point"),
    )

    id = Column(Integer, primary_key=True)
    venue = Column(String(32), nullable=False, index=True)
    market = Column(String(16), nullable=False)
    symbol = Column(String(32), nullable=False, index=True)
    # received | persisted | evaluated | financially_committed |
    # evidence_complete
    point = Column(String(32), nullable=False)
    # Shared origin for every point of the scope: bounds are only
    # comparable (ordering relations, section 5.1) from one origin.
    origin_agg_id = Column(BigInteger, nullable=True)
    # Largest N with [origin, N] fully covered; origin-1 when the
    # first id itself is still a hole; NULL before any coverage.
    contiguous_bound = Column(BigInteger, nullable=True)
    # Largest covered agg_id seen above (or at) the bound.  Naming
    # holes only -- never progress.
    max_seen_agg_id = Column(BigInteger, nullable=True)
    # Merged covered intervals [[start, end], ...] the bound and
    # holes are derived from deterministically after a restart.
    coverage_json = Column(Text, nullable=False, default="[]",
                           server_default="[]")
    # Named holes above the bound: [{"start":..,"end":..,"reason":..}]
    holes_json = Column(Text, nullable=False, default="[]",
                        server_default="[]")
    # Persisted point only: last event-log batch_seq folded into
    # coverage, so sync is incremental instead of rescanning the log.
    last_batch_seq = Column(BigInteger, nullable=True)
    # Persisted point only: highest batch whose rows, head link and
    # anchor were verified before this horizon was recorded, plus
    # that head's fingerprint.  Boot verifies only batches after
    # this trusted horizon; ``verified_fingerprint`` binds it to the
    # progress row's coverage/bound so a tampered horizon is named,
    # never trusted.  NULL on pre-existing rows = verify in full
    # once, then record the horizon.
    verified_batch_seq = Column(BigInteger, nullable=True)
    verified_event_total = Column(BigInteger, nullable=True)
    verified_head_fingerprint = Column(String(64), nullable=True)
    verified_fingerprint = Column(String(64), nullable=True)
    # Fingerprint of (scope, point, origin, bound, coverage): a
    # tampered progress row does not recompute and blocks use.
    fingerprint = Column(String(64), nullable=False, default="",
                         server_default="")
    # Ownership generation that last advanced this point, where the
    # point is generation-fenced (evaluated / financially committed
    # reuse the evaluation checkpoint generation; no second lease).
    generation = Column(BigInteger, nullable=True)
    updated_at = Column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc))


class MarketEventReceipt(Base):
    """Durable Received receipt: a valid observation accepted into a
    durable intake record before it is processed.  One row per
    (scope, agg_id); a folded window receipt covers
    [first_agg_id, agg_id].  Same id with a different fingerprint is
    a named conflict, never silently chosen."""

    __tablename__ = "market_event_receipts"
    __table_args__ = (
        UniqueConstraint(
            "venue", "market", "symbol", "agg_id",
            name="uq_market_event_receipt_key"),
    )

    id = Column(Integer, primary_key=True)
    venue = Column(String(32), nullable=False, index=True)
    market = Column(String(16), nullable=False)
    symbol = Column(String(32), nullable=False, index=True)
    agg_id = Column(BigInteger, nullable=False)
    first_agg_id = Column(BigInteger, nullable=False)
    fingerprint = Column(String(64), nullable=False)
    # live | backfill | legacy_log_reconcile (receipt reconstructed
    # at boot from the persisted log row's own receive time for
    # scopes written before receipts existed -- named, not backdated
    # as if it had been recorded at intake).
    source = Column(String(32), nullable=False)
    receive_time_ms = Column(BigInteger, nullable=False)
    created_at = Column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(timezone.utc))


class EvidenceManifest(Base):
    """Archive evidence manifest (section 5.2): the PostgreSQL side
    of an evidence object.  An archive intent is declared PENDING in
    the same transaction as the batch/transition it archives; it
    becomes COMMITTED only after the object is complete and its
    size/fingerprint verify on read-back.  PENDING past its deadline
    with a matching object is adopted, without one it is ORPHAN;
    COMMITTED whose object later goes missing is MISSING_INCIDENT,
    which regresses Evidence complete and blocks deleting the
    PostgreSQL copy.  Object storage itself is the caller's; this
    table never claims an object it has not verified."""

    __tablename__ = "evidence_manifests"
    __table_args__ = (
        UniqueConstraint("object_key", name="uq_evidence_manifest_object"),
        Index("ix_evidence_manifest_scope_id",
              "venue", "market", "symbol", "id"),
        Index("ix_evidence_manifest_scope_status_start",
              "venue", "market", "symbol", "status",
              "interval_start_agg_id"),
    )

    id = Column(Integer, primary_key=True)
    venue = Column(String(32), nullable=False, index=True)
    market = Column(String(16), nullable=False)
    symbol = Column(String(32), nullable=False, index=True)
    interval_start_agg_id = Column(BigInteger, nullable=False)
    interval_end_agg_id = Column(BigInteger, nullable=False)
    # Immutable content-derived object key (caller's archive layer).
    object_key = Column(String(256), nullable=False)
    object_fingerprint = Column(String(64), nullable=False)
    object_size = Column(BigInteger, nullable=False)
    # PENDING | COMMITTED | ORPHAN | QUARANTINED | MISSING_INCIDENT
    status = Column(String(24), nullable=False, default="PENDING",
                    server_default="PENDING")
    readback_fingerprint = Column(String(64), nullable=True)
    readback_size = Column(BigInteger, nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(timezone.utc))
    updated_at = Column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc))
    committed_at = Column(DateTime(timezone=True), nullable=True)
