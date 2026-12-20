"""Owner policy for released customer surfaces, separate from authorization."""
from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, ForeignKey, Integer, String

from .base import Base


class FeaturePolicy(Base):
    __tablename__ = "feature_policies"
    __table_args__ = (
        CheckConstraint("revision > 0", name="ck_feature_policy_revision"),
        CheckConstraint("(enabled AND reason IS NULL) OR (NOT enabled AND reason IS NOT NULL)", name="ck_feature_policy_reason"),
    )

    feature = Column(String(64), primary_key=True)
    enabled = Column(Boolean, nullable=False)
    reason = Column(String(240), nullable=True)
    revision = Column(Integer, nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)
    updated_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
