"""M4.1: a replayed event is written once under its unique key (trade + type + event time). The same event again is a no-op
(False), a different time or type or trade is a different event, an event without a key (every live/legacy event) is never
affected, and the migration is additive."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatus
from capitalguard.infrastructure.db.repository import UserRepository

T0 = datetime(2026, 12, 8, 1, 0, 0, tzinfo=timezone.utc)


def _trade(db_session, tid):
    user = UserRepository(db_session).find_or_create(telegram_id=tid, first_name="K")
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                  targets=[], status=UserTradeStatus.WATCHLIST, tracking_kind="WATCH")
    db_session.add(t)
    db_session.commit()
    return t


def _n(s, t):
    return s.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).count()


def test_the_same_event_is_written_once(db_session):
    t = _trade(db_session, 99001)
    assert LifecycleService.add_keyed_event(db_session, t, "WATCH_STOP_TOUCHED", T0, {"price": "90"}) is True
    assert LifecycleService.add_keyed_event(db_session, t, "WATCH_STOP_TOUCHED", T0, {"price": "90"}) is False
    db_session.commit()
    assert _n(db_session, t) == 1


def test_a_different_time_type_or_trade_is_another_event(db_session):
    a, b = _trade(db_session, 99002), _trade(db_session, 99003)
    ok = [LifecycleService.add_keyed_event(db_session, a, "X", T0),
          LifecycleService.add_keyed_event(db_session, a, "X", T0 + timedelta(microseconds=1)),
          LifecycleService.add_keyed_event(db_session, a, "Y", T0),
          LifecycleService.add_keyed_event(db_session, b, "X", T0)]
    db_session.commit()
    assert ok == [True] * 4 and _n(db_session, a) == 3 and _n(db_session, b) == 1


def test_a_rolled_back_duplicate_leaves_the_outer_transaction_usable(db_session):
    t = _trade(db_session, 99004)
    LifecycleService.add_keyed_event(db_session, t, "X", T0)
    assert LifecycleService.add_keyed_event(db_session, t, "X", T0) is False
    LifecycleService.add_keyed_event(db_session, t, "X", T0 + timedelta(seconds=1))   # the session still works after the refusal
    db_session.commit()
    assert _n(db_session, t) == 2


def test_the_key_is_timezone_stable():
    naive = LifecycleService.event_key(5, "X", datetime(2026, 12, 8, 1, 0, 0))
    aware = LifecycleService.event_key(5, "X", T0)
    other = LifecycleService.event_key(5, "X", T0.astimezone(timezone(timedelta(hours=3))))
    assert naive == aware == other == "5|X|2026-12-08T01:00:00+00:00"


def test_events_without_a_key_never_collide(db_session):
    t = _trade(db_session, 99005)
    for _ in range(3):
        db_session.add(UserTradeEvent(user_trade_id=t.id, event_type="X", event_timestamp=T0, event_data={}))
    db_session.commit()
    assert _n(db_session, t) == 3 and all(e.event_key is None for e in db_session.query(UserTradeEvent).all())


def test_the_stored_time_is_the_events_own_time_and_the_key_is_deterministic(db_session):
    """(b) event_timestamp is set explicitly from the event time (never the server's now()), so a retry computes the same key."""
    t = _trade(db_session, 99006)
    LifecycleService.add_keyed_event(db_session, t, "X", T0)
    db_session.commit()
    row = db_session.query(UserTradeEvent).filter_by(user_trade_id=t.id).one()
    assert row.event_timestamp.replace(tzinfo=timezone.utc) == T0
    assert row.event_key == LifecycleService.event_key(t.id, "X", T0)


def _migration():
    root = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    return (root / "20261208c_add_user_trade_event_key.py").read_text()


def test_the_migration_is_additive_chained_and_builds_the_index_without_blocking_writes():
    text = _migration()
    assert 'down_revision = "20261208b_add_user_trade_arrival"' in text
    assert 'add_column("user_trade_events", sa.Column("event_key", sa.String(length=160), nullable=True))' in text
    assert "CREATE UNIQUE INDEX CONCURRENTLY" in text and "autocommit_block()" in text      # no write lock on PostgreSQL
    assert "DROP INDEX IF EXISTS" in text                                                    # a failed earlier build is cleared
    for forbidden in ("UPDATE ", "DELETE ", "drop_table", "DROP TABLE", "TRUNCATE"):
        assert forbidden not in text.replace('"""', "").split("def upgrade")[1].split("def downgrade")[0]


def test_the_concurrent_statements_run_inside_the_autocommit_block_only():
    up = _migration().split("def upgrade")[1].split("def downgrade")[0]
    block = up.split("autocommit_block()")[1]
    assert block.index("DROP INDEX IF EXISTS") < block.index("CREATE UNIQUE INDEX CONCURRENTLY")
    assert "CONCURRENTLY" not in up.split("autocommit_block()")[0]


def test_the_migration_runs_on_sqlite_up_and_down(tmp_path):
    """The non-PostgreSQL branch really builds and drops the unique index (alembic operations on a scratch database)."""
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    import importlib.util
    spec = importlib.util.spec_from_file_location("mig", Path(__file__).resolve().parents[1] / "alembic" / "versions" / "20261208c_add_user_trade_event_key.py")
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)
    eng = sa.create_engine(f"sqlite:///{tmp_path}/m.db")
    with eng.begin() as conn:
        conn.execute(sa.text("CREATE TABLE user_trade_events (id INTEGER PRIMARY KEY, event_type TEXT)"))
        conn.execute(sa.text("INSERT INTO user_trade_events (event_type) VALUES ('A'), ('B')"))
        with Operations.context(MigrationContext.configure(conn)):
            mig.upgrade()
            idx = {i["name"]: i for i in sa.inspect(conn).get_indexes("user_trade_events")}
            assert mig.INDEX in idx and idx[mig.INDEX]["unique"]
            assert conn.execute(sa.text("SELECT count(*) FROM user_trade_events WHERE event_key IS NULL")).scalar() == 2   # no backfill
            mig.downgrade()
            assert "event_key" not in {c["name"] for c in sa.inspect(conn).get_columns("user_trade_events")}
