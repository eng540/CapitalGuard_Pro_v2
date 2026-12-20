"""Add one Core policy store. Absence of an override means open."""
from alembic import op
import sqlalchemy as sa

revision = "20261220_feature_policy"
down_revision = "20261218_trailing_restart_cp"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "feature_policies",
        sa.Column("feature", sa.String(64), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.String(240)),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.CheckConstraint("revision > 0", name="ck_feature_policy_revision"),
        sa.CheckConstraint("(enabled AND reason IS NULL) OR (NOT enabled AND reason IS NOT NULL)", name="ck_feature_policy_reason"),
    )


def downgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '2000ms'")
        op.execute("LOCK TABLE feature_policies IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM feature_policies)")):
        raise RuntimeError("Refusing to remove saved owner policies; retain policy rows when rolling back the application")
    op.drop_table("feature_policies")
