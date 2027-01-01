"""Durable market event log tables (architecture phase 1, shadow writer)."""
from datetime import datetime, timezone

from sqlalchemy import (BigInteger, Column, DateTime, Index, Integer,
                        String, Text, UniqueConstraint)

from .base import Base


class MarketEventLog(Base):
    __tablename__ = "market_event_log"
    __table_args__ = (
        UniqueConstraint("venue", "market", "symbol", "agg_id",
                         name="uq_market_event_log_key"),
        # Boot verification / recovery reads one batch in position
        # order; without this composite the planner can only use a
        # single-column index and sort/filter the growing log.
        Index("ix_market_event_log_scope_batch_position",
              "venue", "market", "symbol", "batch_seq", "position"),
    )

    id = Column(Integer, primary_key=True)
    venue = Column(String(32), nullable=False, index=True)
    market = Column(String(16), nullable=False)
    symbol = Column(String(32), nullable=False, index=True)
    agg_id = Column(BigInteger, nullable=False)
    price = Column(String(64), nullable=False)
    qty = Column(String(64), nullable=True)
    event_time_ms = Column(BigInteger, nullable=False)
    receive_time_ms = Column(BigInteger, nullable=False)
    sources = Column(String(32), nullable=False)  # live / backfill / live+backfill
    sequence_state = Column(String(16), nullable=False, default="point",
                            server_default="point")
    window_n = Column(Integer, nullable=False, default=1,
                      server_default="1")
    low = Column(String(64), nullable=True)
    high = Column(String(64), nullable=True)
    event_time_end_ms = Column(BigInteger, nullable=True)
    legs_json = Column(Text, nullable=True)
    fingerprint = Column(String(64), nullable=False)
    batch_seq = Column(BigInteger, nullable=False, index=True)
    position = Column(Integer, nullable=False)


class MarketEventBatchHead(Base):
    __tablename__ = "market_event_batch_head"
    __table_args__ = (
        UniqueConstraint("venue", "market", "symbol", "batch_seq",
                         name="uq_market_event_batch_seq"),
    )

    id = Column(Integer, primary_key=True)
    venue = Column(String(32), nullable=False, index=True)
    market = Column(String(16), nullable=False)
    symbol = Column(String(32), nullable=False, index=True)
    batch_seq = Column(BigInteger, nullable=False)
    id_min = Column(BigInteger, nullable=False)
    id_max = Column(BigInteger, nullable=False)
    event_count = Column(Integer, nullable=False)
    fingerprint = Column(String(64), nullable=False)
    prev_fingerprint = Column(String(64), nullable=False, default="",
                              server_default="")
    created_at = Column(DateTime(timezone=True), nullable=False,
                        default=lambda: datetime.now(timezone.utc))


class MarketEventLogAnchor(Base):
    """Tail anchor for one scope, outside the log tables themselves.

    Updated in the same transaction as every batch write, so deleting
    the tail batch (head + events) leaves the anchor naming a batch
    that no longer exists -- detectable, where the chain alone would
    simply look shorter.  The anchor fingerprint chains each anchor
    state to its predecessor.  Declared limit: an actor who can write
    the whole database can delete/rewrite the anchor too; publishing
    the anchor fingerprint outside the database is the external-anchor
    step the blueprint leaves to an owner decision.
    """
    __tablename__ = "market_event_log_anchor"
    __table_args__ = (
        UniqueConstraint("venue", "market", "symbol",
                         name="uq_market_event_log_anchor_scope"),
    )

    id = Column(Integer, primary_key=True)
    venue = Column(String(32), nullable=False, index=True)
    market = Column(String(16), nullable=False)
    symbol = Column(String(32), nullable=False, index=True)
    anchored_batch_seq = Column(BigInteger, nullable=False)
    anchored_head_fingerprint = Column(String(64), nullable=False)
    anchored_id_max = Column(BigInteger, nullable=False)
    anchored_event_total = Column(BigInteger, nullable=False)
    anchor_fingerprint = Column(String(64), nullable=False)
    prev_anchor_fingerprint = Column(String(64), nullable=False,
                                     default="", server_default="")
    updated_at = Column(DateTime(timezone=True), nullable=False,
                        default=lambda: datetime.now(timezone.utc))
