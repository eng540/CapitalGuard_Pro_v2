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


def test_the_migration_is_additive_and_chained():
    root = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    text = (root / "20261208c_add_user_trade_event_key.py").read_text()
    assert 'down_revision = "20261208b_add_user_trade_arrival"' in text
    assert "add_column" in text and "nullable=True" in text and "unique=True" in text
    assert "op.execute" not in text and "drop_table" not in text
