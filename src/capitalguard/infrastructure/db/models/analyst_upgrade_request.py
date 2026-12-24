"""Durable analyst-upgrade request (outputs D).

A request survives restarts (it is not process memory), and a rejection
carries the owner's recorded reason back to the requester.  One pending
request per user is a database constraint, not a check-then-insert race.
The owner notice is durable too: ``owner_notified_at`` stays null until a
send to the owner actually succeeds, with attempts/next-retry recorded, so
a failed first send is redelivered by the unattended job-queue sweep when
due (owner list and resubmission retry only sweep sooner) instead of
stranding the request where nobody can decide it.  Sending itself is
claimed atomically on the row (``owner_notice_claim_token`` +
``owner_notice_claim_expires_at``): exactly one sender — sweep, owner entry
or requester resubmission — holds the claim across the Telegram await, and
an expired claim (crash, cancellation, unconfirmed outcome) is recoverable
by the next due sender instead of stranding or duplicating silently.
"""
from sqlalchemy import (BigInteger, CheckConstraint, Column, DateTime, Index,
                        Integer, String, Text, func, text)

from .base import Base


class AnalystUpgradeRequest(Base):
    __tablename__ = "analyst_upgrade_requests"

    id = Column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id = Column(BigInteger, nullable=False, index=True)
    # pending | approved | rejected
    status = Column(String(16), nullable=False, default="pending",
                    server_default="pending")
    # Snapshot for the owner's pending list / redelivery after restarts.
    requester_name = Column(String(128), nullable=True)
    requester_username = Column(String(64), nullable=True)
    owner_notified_at = Column(DateTime(timezone=True), nullable=True)
    owner_notice_attempts = Column(Integer, nullable=False, default=0,
                                   server_default="0")
    owner_notice_next_at = Column(DateTime(timezone=True), nullable=True)
    # Provider-imposed RetryAfter cooldown, kept apart from the ordinary
    # backoff above: a manual resubmission may bypass our own backoff but
    # never Telegram's explicit cooldown, on any send path.  Recorded on
    # the row that drew it but enforced destination-wide in the claim
    # gate (every notice goes to the same admin chat): an unexpired
    # value on any row blocks every other request's send until expiry,
    # whatever that row's status is now — deciding the causing request
    # does not lift Telegram's ban on the destination.
    owner_notice_retry_after_until = Column(DateTime(timezone=True), nullable=True)
    # Atomic send claim (lease): set only by the conditional UPDATE that
    # wins the row; cleared on a proven outcome, left to expire on an
    # unconfirmed one so no second sender can race the first.
    owner_notice_claim_token = Column(String(36), nullable=True)
    owner_notice_claim_expires_at = Column(DateTime(timezone=True), nullable=True)
    decision_reason = Column(Text, nullable=True)
    decided_by_telegram_id = Column(BigInteger, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    decided_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("status IN ('pending','approved','rejected')",
                        name="ck_analyst_upgrade_requests_status"),
        Index("uq_analyst_upgrade_requests_one_pending", "telegram_user_id",
              unique=True,
              postgresql_where=text("status = 'pending'"),
              sqlite_where=text("status = 'pending'")),
    )
