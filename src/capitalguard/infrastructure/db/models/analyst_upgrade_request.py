"""Durable analyst-upgrade request (outputs D).

A request survives restarts (it is not process memory), and a rejection
carries the owner's recorded reason back to the requester.  One pending
request per user; decided rows stay as the record.
"""
from sqlalchemy import (BigInteger, CheckConstraint, Column, DateTime,
                        Integer, String, Text, func)

from .base import Base


class AnalystUpgradeRequest(Base):
    __tablename__ = "analyst_upgrade_requests"

    id = Column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id = Column(BigInteger, nullable=False, index=True)
    # pending | approved | rejected
    status = Column(String(16), nullable=False, default="pending",
                    server_default="pending")
    decision_reason = Column(Text, nullable=True)
    decided_by_telegram_id = Column(BigInteger, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    decided_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("status IN ('pending','approved','rejected')",
                        name="ck_analyst_upgrade_requests_status"),
    )
