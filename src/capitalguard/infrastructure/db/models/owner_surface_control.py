"""Owner-set restriction for one implemented surface (open by default)."""
from sqlalchemy import BigInteger, CheckConstraint, Column, DateTime, String

from .base import Base


class OwnerSurfaceControl(Base):
    __tablename__ = "owner_surface_controls"

    surface_key = Column(String(64), primary_key=True)
    state = Column(String(16), nullable=False)  # "open" | "restricted" | "paused"
    reason = Column(String(500), nullable=False, default="", server_default="")
    __table_args__ = (CheckConstraint(
        "state IN ('open', 'restricted', 'paused')",
        name="ck_owner_surface_controls_state"),)
    updated_by_telegram_id = Column(BigInteger, nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=True)
