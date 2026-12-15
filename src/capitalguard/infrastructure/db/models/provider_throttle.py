"""Shared durable provider-throttle gate (single row).

Written when the market-data provider answers 429/418; read before every historical
request. Database-backed so the wait survives restarts and is shared by every worker.
Counts/state only: no payload, symbol or account data.
"""
from sqlalchemy import Column, DateTime, Integer, String, func

from .base import Base


class ProviderThrottle(Base):
    __tablename__ = "provider_throttle"

    id = Column(Integer, primary_key=True)   # singleton row, id = 1
    not_before = Column(DateTime(timezone=True), nullable=True)
    reason = Column(String(24), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
