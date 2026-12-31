"""Durable market gap + captured-evidence manifest tables.

Section 4.2/4.4 of the approved final architecture audit: the gap is a
persisted entity (half-open interval, named state), and captured
evidence is manifested with fingerprints before any evaluation reads
it.  This module is standalone: it does not touch alert_service, the
checkpoint/lease owners' files, or the old backfill path.
"""
from datetime import datetime, timezone

from sqlalchemy import (BigInteger, Boolean, Column, DateTime, Index,
                        Integer, String, Text, UniqueConstraint)

from .base import Base


class MarketGapRow(Base):
    __tablename__ = "market_gaps"
    __table_args__ = (
        Index("ix_market_gaps_scope_state", "venue", "market", "symbol",
              "state"),
        Index("ix_market_gaps_retention", "retention_deadline_ms"),
    )

    id = Column(Integer, primary_key=True)
    venue = Column(String(32), nullable=False, index=True)
    market = Column(String(16), nullable=False)
    symbol = Column(String(32), nullable=False, index=True)
    cause = Column(String(32), nullable=False)
    state = Column(String(32), nullable=False, default="SUSPECTED",
                   server_default="SUSPECTED", index=True)
    # Half-open [start, end_exclusive); end NULL = still unknown.
    start_agg_id = Column(BigInteger, nullable=True)
    end_agg_id_exclusive = Column(BigInteger, nullable=True)
    start_time_ms = Column(BigInteger, nullable=True)
    end_time_ms_exclusive = Column(BigInteger, nullable=True)
    retention_deadline_ms = Column(BigInteger, nullable=True)
    financial_decisiveness = Column(Integer, nullable=False, default=0,
                                    server_default="0")
    origin_ids_json = Column(Text, nullable=False, default="[]",
                             server_default="[]")
    unprovable_reason = Column(String(64), nullable=True)
    held_reason = Column(Text, nullable=True)
    disposition = Column(Text, nullable=True)
    proof_plan_fingerprint = Column(String(64), nullable=True)
    history_json = Column(Text, nullable=False, default="[]",
                          server_default="[]")
    created_at = Column(DateTime(timezone=True), nullable=False,
                        default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime(timezone=True), nullable=False,
                        default=lambda: datetime.now(timezone.utc),
                        onupdate=lambda: datetime.now(timezone.utc))


class MarketGapEvidenceRow(Base):
    """One captured evidence object, manifested before evaluation."""
    __tablename__ = "market_gap_evidence"
    __table_args__ = (
        UniqueConstraint("gap_id", "kind", "start_ms", "end_ms_exclusive",
                         "fingerprint", name="uq_market_gap_evidence_obj"),
        Index("ix_market_gap_evidence_gap", "gap_id", "kind"),
    )

    id = Column(Integer, primary_key=True)
    gap_id = Column(Integer, nullable=False, index=True)
    kind = Column(String(16), nullable=False)  # agg | candle | proof_plan
    start_ms = Column(BigInteger, nullable=False)
    end_ms_exclusive = Column(BigInteger, nullable=False)
    fingerprint = Column(String(64), nullable=False)
    item_count = Column(Integer, nullable=False, default=0,
                        server_default="0")
    verified = Column(Boolean, nullable=False, default=False,
                      server_default="0")
    verify_reasons_json = Column(Text, nullable=False, default="[]",
                                 server_default="[]")
    captured_at = Column(DateTime(timezone=True), nullable=False,
                         default=lambda: datetime.now(timezone.utc))
