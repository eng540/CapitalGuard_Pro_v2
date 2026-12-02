"""Durable retry queue for forwarded messages whose AI reading failed on every provider route.

Nothing is dropped: a job stays QUEUED (or EXHAUSTED, kept for a human) until its message has been answered."""
from sqlalchemy import BigInteger, Column, DateTime, Index, Integer, String, func

from .base import Base, JSON_TYPE


class AiRetryJob(Base):
    __tablename__ = "ai_retry_jobs"

    id = Column(Integer, primary_key=True)
    update_id = Column(BigInteger, nullable=False, unique=True)  # one job per Telegram update (idempotent enqueue)
    telegram_user_id = Column(BigInteger, nullable=False)
    chat_id = Column(BigInteger, nullable=False)
    kind = Column(String(16), nullable=False, default="FORWARD")
    update_json = Column(JSON_TYPE, nullable=True)  # the raw Telegram update; cleared once the job is DONE
    status = Column(String(16), nullable=False, default="QUEUED", server_default="QUEUED")  # QUEUED RUNNING DONE EXHAUSTED
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    last_error_code = Column(String(64), nullable=True)  # exception class or failure class only, never message text
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    done_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (Index("ix_ai_retry_jobs_status_next", "status", "next_attempt_at"),)
