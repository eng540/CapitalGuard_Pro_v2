"""V5-01: additive Stage B migration against a disposable PostgreSQL cluster."""
import pytest
from alembic import command
from sqlalchemy import inspect, text
from tests.test_pg_migrations_roundtrip import cfg, pytestmark  # noqa: F401

OLD = '20261208d_add_user_trade_replay_marker'
NEW = '20261213_add_stage_b_acceptance'
FIELDS = {'native_order_kind', 'native_price_policy', 'native_acceptance_revision', 'native_eligible_at'}


def _seed(eng):
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO users (id,telegram_user_id,user_type,is_active) VALUES (1,982301,'ANALYST',true)"))
        conn.execute(text(
            'INSERT INTO recommendations (id,analyst_id,asset,side,entry,stop_loss,targets,status,order_type,exit_strategy) '
            "VALUES (1,1,'BTCUSDT','LONG',100,95,'[]','PENDING','STOP_MARKET','CLOSE_AT_FINAL_TP'),"
            "(2,1,'ETHUSDT','SHORT',100,105,'[]','PENDING','LIMIT','CLOSE_AT_FINAL_TP')"
        ))


def _rows(eng, *, without_native=False):
    projection = 'to_jsonb(r) ' + ''.join(f"- '{field}' " for field in sorted(FIELDS)) if without_native else 'to_jsonb(r)'
    with eng.connect() as conn:
        return list(conn.scalars(text(f'SELECT {projection} FROM recommendations r ORDER BY id')))


def test_stage_b_adds_nullable_fields_without_reinterpreting_existing_records(cfg):
    c, eng = cfg
    command.upgrade(c, OLD)
    _seed(eng)
    before = _rows(eng)
    command.upgrade(c, NEW)
    columns = {col['name']: col for col in inspect(eng).get_columns('recommendations')}
    assert all(columns[field]['nullable'] and columns[field]['default'] is None for field in FIELDS)
    assert columns['native_eligible_at']['type'].timezone is True
    assert _rows(eng, without_native=True) == before
    assert all(row[field] is None for row in _rows(eng) for field in FIELDS)
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from capitalguard.infrastructure.db.models import Recommendation

    with Session(eng) as session:
        stmt = select(Recommendation).order_by(Recommendation.id)
        assert all(field not in str(stmt) for field in FIELDS)
        legacy = session.scalars(stmt).all()
        assert len(legacy) == 2 and all(FIELDS <= inspect(row).unloaded for row in legacy)
        assert all(getattr(row, field) is None for row in legacy for field in FIELDS)
    command.downgrade(c, OLD)
    assert _rows(eng) == before
    command.upgrade(c, NEW)
    assert _rows(eng, without_native=True) == before


@pytest.mark.parametrize('field,value', [
    ('native_order_kind', "'BREAKOUT'"), ('native_price_policy', "'WRITTEN_FIXED'"),
    ('native_acceptance_revision', "'fixture-revision'"), ('native_eligible_at', "'2026-12-13T10:00:00Z'"),
])
def test_downgrade_refuses_to_erase_even_one_populated_field(cfg, field, value):
    c, eng = cfg
    command.upgrade(c, NEW)
    _seed(eng)
    with eng.begin() as conn:
        conn.execute(text(f'UPDATE recommendations SET {field}={value} WHERE id=1'))
    before = _rows(eng)
    with pytest.raises(RuntimeError, match='Refusing to drop populated'):
        command.downgrade(c, OLD)
    assert _rows(eng) == before
    with eng.connect() as conn:
        assert conn.scalar(text('SELECT version_num FROM alembic_version')) == NEW


def test_compatible_bootstrap_retains_revision_and_native_values(cfg, tmp_path):
    from pathlib import Path
    from shutil import copytree

    from alembic.config import Config
    from alembic.util.exc import CommandError

    c, eng = cfg
    command.upgrade(c, 'head')
    _seed(eng)
    with eng.begin() as conn:
        conn.execute(text("UPDATE recommendations SET native_order_kind='BREAKOUT', "
                          "native_price_policy='WRITTEN_FIXED', native_acceptance_revision='fixture', "
                          "native_eligible_at='2026-12-13T10:00:00Z' WHERE id=1"))
    before = _rows(eng)

    # Reconstruct the pre-#715 Alembic graph; the review head makes no other graph changes.
    old_path = tmp_path / 'base_alembic'
    copytree(Path(c.get_main_option('script_location')), old_path,
             ignore=lambda _path, names: {'20261213_add_stage_b_acceptance.py', '20261213b_add_stage_b_progress.py', '__pycache__'} & set(names))
    old_boot = Config(c.config_file_name)
    old_boot.set_main_option('script_location', str(old_path))
    with pytest.raises(CommandError, match='Can.t locate revision identified by'):
        command.upgrade(old_boot, 'head')  # Same Alembic command as the old entrypoint.
    assert _rows(eng) == before

    # A schema-compatible rollback candidate retains the migration on the old
    # behavior baseline. Its startup command is a no-op on the migrated database.
    command.upgrade(c, 'head')
    assert _rows(eng) == before
    with eng.connect() as conn:
        assert conn.scalar(text('SELECT version_num FROM alembic_version')) == '20261213b_add_stage_b_progress'



def test_upgrade_lock_contention_aborts_without_partial_columns_then_retries(cfg):
    from sqlalchemy.exc import DBAPIError

    c, eng = cfg
    command.upgrade(c, OLD)
    _seed(eng)
    before = _rows(eng)
    with eng.begin() as holder:
        holder.execute(text('LOCK TABLE recommendations IN ACCESS SHARE MODE'))
        with pytest.raises(DBAPIError) as error:
            command.upgrade(c, NEW)
        assert error.value.orig.sqlstate == '55P03'  # lock_not_available
        assert 'lock timeout' in str(error.value.orig)
        with eng.connect() as check:
            assert check.scalar(text('SELECT version_num FROM alembic_version')) == OLD
        assert FIELDS.isdisjoint(col['name'] for col in inspect(eng).get_columns('recommendations'))
        assert _rows(eng) == before
    command.upgrade(c, NEW)
    assert _rows(eng, without_native=True) == before


def test_progress_migration_is_empty_on_old_rows_and_will_not_drop_a_checkpoint(cfg):
    c, eng = cfg
    command.upgrade(c, NEW)
    _seed(eng)
    command.upgrade(c, 'head')
    with eng.begin() as conn:
        assert conn.scalar(text('SELECT count(*) FROM recommendations WHERE native_entry_progress IS NOT NULL')) == 0
        conn.execute(text("UPDATE recommendations SET native_entry_progress='{}' WHERE id=1"))
    with pytest.raises(RuntimeError, match='populated Stage B entry progress'):
        command.downgrade(c, NEW)
    with eng.connect() as conn:
        assert conn.scalar(text('SELECT native_entry_progress FROM recommendations WHERE id=1')) == {}
