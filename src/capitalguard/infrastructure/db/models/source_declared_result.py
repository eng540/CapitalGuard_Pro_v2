"""The result a signal's SOURCE declared (audit P1-3). Stored apart from the simulation; neither is copied into the other."""
from sqlalchemy import Column, DateTime, ForeignKey, Integer, Numeric, String, func

from .base import Base


class SourceDeclaredResult(Base):
    __tablename__ = "source_declared_results"

    id = Column(Integer, primary_key=True)
    user_trade_id = Column(Integer, ForeignKey("user_trades.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    exit_price = Column(Numeric(30, 10), nullable=True)
    return_pct = Column(Numeric(12, 4), nullable=True)      # as declared by the source, not recomputed
    duration_seconds = Column(Integer, nullable=True)
    closed_by = Column(String(16), nullable=True)           # MANUAL | AUTO | NULL when the source did not say
    declared_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    note = Column(String(500), nullable=True)
