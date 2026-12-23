"""Durable work record for resuming a PARTIAL channel audit.

One job per audit batch (unique batch_id): the same owner, audit id, scope
and sample resume after the provider Retry-After boundary. A PARTIAL audit
is only ever described as scheduled while this record exists; the claim
(SCHEDULED -> CLAIMED with a lease) is what keeps two workers from running
the same resume, and EXHAUSTED carries the named reason it stopped.
"""
from sqlalchemy import (
    BigInteger, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer,
    String, func,
)

from .base import Base, JSON_TYPE


class ChannelAuditRetryJob(Base):
    __tablename__ = "channel_audit_retry_jobs"

    id = Column(Integer, primary_key=True)
    batch_id = Column(Integer, ForeignKey("historical_import_batches.id"),
                      nullable=False, unique=True)
    actor_id = Column(Integer, nullable=False)
    # SCHEDULED (due at next_attempt_at) | CLAIMED (lease_until) |
    # DONE (nothing unread left) | EXHAUSTED (named last_reason)
    status = Column(String(16), nullable=False, default="SCHEDULED",
                    server_default="SCHEDULED")
    receipt_ids = Column(JSON_TYPE, nullable=True)  # due rows only
    rounds = Column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at = Column(DateTime(timezone=True), nullable=False,
                             server_default=func.now())
    lease_until = Column(DateTime(timezone=True), nullable=True)
    claim_token = Column(String(64), nullable=True)
    last_reason = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False,
                        server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False,
                        server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint(
            "status IN ('SCHEDULED', 'CLAIMED', 'DONE', 'EXHAUSTED')",
            name="ck_channel_audit_retry_jobs_status"),
        Index("ix_channel_audit_retry_jobs_status_next", "status", "next_attempt_at"),
    )
