"""Add ai_retry_jobs: durable retry queue for messages whose AI reading failed on every route.

New table only. Nothing existing is altered.

Revision ID: 20261130_add_ai_retry_jobs
Revises: 20260910_reconcile_model_drift
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261130_add_ai_retry_jobs"
down_revision = "20260910_reconcile_model_drift"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ai_retry_jobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("update_id", sa.BigInteger(), nullable=False),
        sa.Column("telegram_user_id", sa.BigInteger(), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False, server_default="FORWARD"),
        sa.Column("update_json", sa.JSON().with_variant(postgresql.JSONB(), "postgresql"), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="QUEUED"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("done_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("update_id", name="uq_ai_retry_jobs_update_id"),
    )
    op.create_index("ix_ai_retry_jobs_status_next", "ai_retry_jobs", ["status", "next_attempt_at"])


def downgrade() -> None:
    op.drop_index("ix_ai_retry_jobs_status_next", table_name="ai_retry_jobs")
    op.drop_table("ai_retry_jobs")
