"""Operational admission state for the public Spot transport, not trade data."""
from sqlalchemy import CheckConstraint, Column, DateTime, Integer, String

from .base import Base


class NativeSpotProbeGate(Base):
    __tablename__ = 'native_spot_probe_gate'
    __table_args__ = (
        CheckConstraint('id = 1', name='ck_native_spot_probe_singleton'),
        CheckConstraint('claim IS NULL OR not_before IS NULL', name='ck_native_spot_probe_claim'),
    )

    id = Column(Integer, primary_key=True)
    claim = Column(String(32), nullable=True)
    not_before = Column(DateTime(timezone=True), nullable=True)
    claim_expires_at = Column(DateTime(timezone=True), nullable=True)
