"""Add profit_stop_trailing_unit to recommendations and user_trades (F-50).

Additive only: two nullable columns. Rows that already carry a trailing value
are backfilled to 'legacy_guess', which keeps the pre-F-50 <=10 heuristic for
them verbatim; only rows with an explicit stored unit change interpretation.

Revision ID: 20261206b_add_trailing_unit
Revises: 20261206_add_recommendation_cancelled_status
"""

from alembic import op
import sqlalchemy as sa


revision = "20261206b_add_trailing_unit"
down_revision = "20261206_add_recommendation_cancelled_status"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("recommendations", sa.Column("profit_stop_trailing_unit", sa.String(20), nullable=True))
    op.add_column("user_trades", sa.Column("profit_stop_trailing_unit", sa.String(20), nullable=True))
    op.execute("UPDATE recommendations SET profit_stop_trailing_unit = 'legacy_guess' WHERE profit_stop_trailing_value IS NOT NULL AND profit_stop_trailing_unit IS NULL")
    op.execute("UPDATE user_trades SET profit_stop_trailing_unit = 'legacy_guess' WHERE profit_stop_trailing_value IS NOT NULL AND profit_stop_trailing_unit IS NULL")


def downgrade() -> None:
    op.drop_column("user_trades", "profit_stop_trailing_unit")
    op.drop_column("recommendations", "profit_stop_trailing_unit")
