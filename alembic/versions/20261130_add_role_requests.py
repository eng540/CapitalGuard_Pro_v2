"""Add role_requests: in-bot requests for analyst access, decided by the admin with one tap.

New table only. Nothing existing is altered.

Revision ID: 20261130_add_role_requests
Revises: 20261130_add_ai_retry_jobs
"""

from alembic import op
import sqlalchemy as sa

revision = "20261130_add_role_requests"
down_revision = "20261130_add_ai_retry_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "role_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("requested_role", sa.String(16), nullable=False, server_default="ANALYST"),
        sa.Column("status", sa.String(16), nullable=False, server_default="PENDING"),
        sa.Column("note", sa.String(200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_by_telegram_id", sa.BigInteger(), nullable=True),
        sa.Column("decision_note", sa.String(200), nullable=True),
        sa.Column("admin_chat_id", sa.BigInteger(), nullable=True),
        sa.Column("admin_message_id", sa.BigInteger(), nullable=True),
    )
    op.create_index("ix_role_requests_user_id", "role_requests", ["user_id"])
    op.create_index(
        "uq_role_requests_one_pending_per_user", "role_requests", ["user_id"], unique=True,
        postgresql_where=sa.text("status = 'PENDING'"),
    )


def downgrade() -> None:
    op.drop_index("uq_role_requests_one_pending_per_user", table_name="role_requests")
    op.drop_index("ix_role_requests_user_id", table_name="role_requests")
    op.drop_table("role_requests")
