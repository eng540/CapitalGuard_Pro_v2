"""Plans and caps schema (PR 1 of the plans design note). Additive only; seeds three plans and study-default limits.

No behaviour reads these tables yet except EntitlementService.plan_for/limit_for (not wired to any handler).

Revision ID: 20261207_add_plans_and_caps
Revises: 20261206_add_stop_activation_price
"""
from alembic import op
import sqlalchemy as sa

revision = "20261207_add_plans_and_caps"
down_revision = "20261206_add_stop_activation_price"
branch_labels = None
depends_on = None

SEED_PLANS = [("FREE", "Free"), ("PRO", "Pro"), ("ANALYST", "Analyst")]
# PLACEHOLDER study defaults. These are constants of this migration, NOT application settings, and NOT an owner
# approval of any number: the owner decides the values; nothing here is enforced. NULL = unlimited. ANALYST has no
# numeric caps in phase 1.
SEED_LIMITS = [
    ("FREE", "ACTIVE_TRACKED_RECS", 5), ("FREE", "CHANNELS", 1), ("FREE", "HISTORICAL_FORWARDS_PER_DAY", 5),
    ("PRO", "ACTIVE_TRACKED_RECS", 50), ("PRO", "CHANNELS", 5), ("PRO", "HISTORICAL_FORWARDS_PER_DAY", 30),
    ("ANALYST", "ACTIVE_TRACKED_RECS", None), ("ANALYST", "CHANNELS", None), ("ANALYST", "HISTORICAL_FORWARDS_PER_DAY", None),
]


def upgrade() -> None:
    plans = op.create_table(
        "plan_definitions",
        sa.Column("code", sa.String(32), primary_key=True),
        sa.Column("display_name", sa.String(80), nullable=False),
        sa.Column("is_active", sa.Integer, nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    limits = op.create_table(
        "plan_limits",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("plan_code", sa.String(32), sa.ForeignKey("plan_definitions.code", ondelete="CASCADE"), nullable=False),
        sa.Column("limit_key", sa.String(64), nullable=False),
        sa.Column("limit_value", sa.Integer, nullable=True),
        sa.UniqueConstraint("plan_code", "limit_key", name="uq_plan_limits_plan_key"),
    )
    op.create_index("ix_plan_limits_plan_code", "plan_limits", ["plan_code"])
    op.create_table(
        "user_plan_assignments",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("plan_code", sa.String(32), sa.ForeignKey("plan_definitions.code"), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("source", sa.String(24), nullable=False, server_default="ADMIN_GRANT"),
        sa.Column("actor_user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("idempotency_key", sa.String(160), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_user_plan_assignments_user_id", "user_plan_assignments", ["user_id"])
    op.create_table(
        "usage_events",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("meter_key", sa.String(64), nullable=False),
        sa.Column("quantity", sa.Integer, nullable=False, server_default="1"),
        sa.Column("occurred_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("ref_type", sa.String(40), nullable=True),
        sa.Column("ref_id", sa.String(80), nullable=True),
        sa.Column("idempotency_key", sa.String(160), nullable=False, unique=True),
        sa.Column("metadata_json", sa.JSON, nullable=True),
    )
    op.create_index("ix_usage_events_user_id", "usage_events", ["user_id"])
    op.create_index("ix_usage_events_meter_key", "usage_events", ["meter_key"])
    op.create_index("ix_usage_events_occurred_at", "usage_events", ["occurred_at"])
    op.bulk_insert(plans, [{"code": c, "display_name": n} for c, n in SEED_PLANS])
    op.bulk_insert(limits, [{"plan_code": p, "limit_key": k, "limit_value": v} for p, k, v in SEED_LIMITS])


def downgrade() -> None:
    op.drop_table("usage_events")
    op.drop_table("user_plan_assignments")
    op.drop_table("plan_limits")
    op.drop_table("plan_definitions")
