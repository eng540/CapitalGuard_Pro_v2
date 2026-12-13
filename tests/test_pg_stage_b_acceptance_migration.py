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
