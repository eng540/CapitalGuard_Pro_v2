"""Legacy path: a database whose historical_signal_attributions lacked reviewed_by_user_id when the repair
revisions ran must still downgrade all the way to base (real PostgreSQL, same guards as the other PG tests)."""
from sqlalchemy import text

from tests.test_pg_migrations_roundtrip import cfg, pytestmark  # noqa: F401


def test_legacy_review_column_created_by_repair_downgrades_to_base(cfg):
    from alembic import command

    c, eng = cfg
    command.upgrade(c, "20260822_add_historical_market_evidence")
    with eng.begin() as conn:
        conn.execute(text("ALTER TABLE historical_signal_attributions DROP COLUMN reviewed_by_user_id"))  # emulate legacy shape
    command.upgrade(c, "head")
    with eng.connect() as conn:
        assert conn.execute(text("select count(*) from information_schema.columns where table_name='historical_signal_attributions' and column_name='reviewed_by_user_id'")).scalar() == 1
    command.downgrade(c, "base")
    with eng.connect() as conn:
        assert conn.execute(text("select count(*) from pg_tables where schemaname='public' and tablename <> 'alembic_version'")).scalar() == 0
