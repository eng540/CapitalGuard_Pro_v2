"""Add chart_levels_records: isolated CHART_LEVELS records (lab review chats). New table only.

Revision ID: 20261201_add_chart_levels_records
Revises: 20261130_add_ai_retry_jobs
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261201_add_chart_levels_records"
down_revision = "20261130_add_ai_retry_jobs"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "chart_levels_records",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("record_type", sa.String(16), nullable=False, server_default="CHART_LEVELS"),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=True),
        sa.Column("telegram_user_id", sa.BigInteger(), nullable=True),
        sa.Column("levels_blob", _JSON, nullable=False),
        sa.Column("plausibility_blob", _JSON, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("chat_id", "message_id", name="uq_chart_levels_records_chat_message"),
    )


def downgrade() -> None:
    op.drop_table("chart_levels_records")
