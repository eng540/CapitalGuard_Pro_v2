"""Durable analyst-upgrade request (outputs D).

A request survives restarts (it is not process memory), and a rejection
carries the owner's recorded reason back to the requester.  One pending
request per user is a database constraint, not a check-then-insert race.
The owner notice is durable too: ``owner_notified_at`` stays null until a
send to the owner actually succeeds, with attempts/next-retry recorded, so
a failed first send is redelivered by the unattended job-queue sweep when
due (owner list and resubmission retry only sweep sooner) instead of
stranding the request where nobody can decide it.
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
