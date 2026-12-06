"""Add recommendations.entry_activation_price / entry_activation_late (additive, nullable, H2 STOP_MARKET).
Nothing existing is altered or deleted.

Revision ID: 20261206_add_stop_activation_price
Revises: 20261205_add_source_declared_results
"""
from alembic import op
import sqlalchemy as sa

revision = "20261206_add_stop_activation_price"
down_revision = "20261205_add_source_declared_results"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("recommendations", sa.Column("entry_activation_price", sa.Numeric(20, 8), nullable=True))
    op.add_column("recommendations", sa.Column("entry_activation_late", sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column("recommendations", "entry_activation_late")
    op.drop_column("recommendations", "entry_activation_price")
