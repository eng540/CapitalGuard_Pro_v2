"""Plans and caps schema (design note CG-plans-and-caps, PR 1): additive, no enforcement, no payment.

Extends the existing entitlement area (EntitlementGrant / SubscriptionLedgerEntry); it does not replace it.
Seeded limit values (see the migration) are placeholders, not an owner approval, and nothing enforces them.
A user with no assignment row is on FREE (there is no backfill; existing analysts too until assigned explicitly). Source PAYMENT is deliberately not defined in this phase.
"""
from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, UniqueConstraint, func

from .base import Base, JSON_TYPE


class PlanDefinition(Base):
    __tablename__ = "plan_definitions"

    code = Column(String(32), primary_key=True)
    display_name = Column(String(80), nullable=False)
    is_active = Column(Integer, nullable=False, server_default="1")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class PlanLimit(Base):
    """limit_value NULL means unlimited."""

    __tablename__ = "plan_limits"
    __table_args__ = (UniqueConstraint("plan_code", "limit_key", name="uq_plan_limits_plan_key"),)

    id = Column(Integer, primary_key=True)
    plan_code = Column(String(32), ForeignKey("plan_definitions.code", ondelete="CASCADE"), nullable=False, index=True)
    limit_key = Column(String(64), nullable=False)
    limit_value = Column(Integer, nullable=True)


class UserPlanAssignment(Base):
    __tablename__ = "user_plan_assignments"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    plan_code = Column(String(32), ForeignKey("plan_definitions.code"), nullable=False)
    starts_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    ends_at = Column(DateTime(timezone=True), nullable=True)
    source = Column(String(24), nullable=False, server_default="ADMIN_GRANT")
    actor_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    idempotency_key = Column(String(160), nullable=False, unique=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class UsageEvent(Base):
    """Append-only meter record; a counter is a SUM over a window."""

    __tablename__ = "usage_events"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    meter_key = Column(String(64), nullable=False, index=True)
    quantity = Column(Integer, nullable=False, server_default="1")
    occurred_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    ref_type = Column(String(40), nullable=True)
    ref_id = Column(String(80), nullable=True)
    idempotency_key = Column(String(160), nullable=False, unique=True)
    metadata_json = Column(JSON_TYPE, nullable=True)
