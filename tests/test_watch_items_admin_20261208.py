"""/watch_items: admin-only, read-only list of WATCH items. Ids, status and times only; no user ids, names or text."""
import inspect
from datetime import datetime, timezone
from decimal import Decimal as D

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.historical_inspect_service import watch_items
from capitalguard.infrastructure.db.models import User, UserTrade, UserTradeStatus
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models.user_trade_event import UserTradeEvent

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)


def _s():
    e = create_engine("sqlite://")
    Base.metadata.create_all(e)
    return sessionmaker(bind=e)()


def _trade(s, user, kind, closed=None):
    t = UserTrade(user_id=user.id, asset="ETHUSDT", side="LONG", entry=D("1460"), stop_loss=D("1452"), targets=[{"price": "1470"}],
                  status=UserTradeStatus.WATCHLIST if closed is None else UserTradeStatus.CANCELLED,
                  tracking_kind=kind, closed_at=closed, original_published_at=NOW)
    s.add(t)
    s.flush()
    return t


def test_lists_only_watch_rows_with_status_and_newest_event_and_no_user_data():
    s = _s()
    u = User(telegram_user_id=987654321)
    s.add(u)
    s.flush()
    w1 = _trade(s, u, "WATCH")
    w2 = _trade(s, u, "WATCH", closed=NOW)
    _trade(s, u, "PERSONAL")                                       # not a WATCH row: must not appear
    s.add(UserTradeEvent(user_trade_id=w2.id, event_type="WATCH_STOP_TOUCHED", event_timestamp=NOW))
    s.commit()
    out = watch_items(s)
    assert "عناصر المراقبة: 2، مفتوحة: 1، المعروض: 2" in out
    assert f"#{w1.id} ETHUSDT LONG" in out and "آخر_حدث=-@-" in out
    assert f"#{w2.id}" in out and "WATCH_STOP_TOUCHED" in out and "CANCELLED" in out.upper()
    assert out.count("#") == 2
    assert "987654321" not in out


def test_empty_and_limit_clamped_and_no_writes():
    s = _s()
    assert "عناصر المراقبة: 0، مفتوحة: 0، المعروض: 0" in watch_items(s, limit=-3)
    assert s.query(UserTrade).count() == 0


def test_limit_shows_the_newest_first():
    s = _s()
    u = User(telegram_user_id=1)
    s.add(u)
    s.flush()
    ids = [_trade(s, u, "WATCH").id for _ in range(3)]
    s.commit()
    out = watch_items(s, limit=1)
    assert f"#{ids[-1]} " in out and f"#{ids[0]} " not in out and "المعروض: 1" in out


def test_command_is_registered_admin_only_and_read_only():
    from capitalguard.interfaces.telegram import admin_commands as a
    src = inspect.getsource(a)
    assert 'CommandHandler("watch_items", watch_items_cmd, filters=admin_filter)' in src
    body = inspect.getsource(a.watch_items_cmd)
    assert "_is_admin(update.effective_chat.id)" in body and ".add(" not in body and ".commit(" not in body
    svc = inspect.getsource(watch_items)
    assert ".add(" not in svc and ".commit(" not in svc and ".delete(" not in svc and ".update(" not in svc


def test_upper_bound_is_pinned_and_output_fits_one_telegram_message():
    from capitalguard.application.services.historical_inspect_service import WATCH_ITEMS_MAX
    s = _s()
    u = User(telegram_user_id=2)
    s.add(u)
    s.flush()
    for _ in range(WATCH_ITEMS_MAX + 8):
        t = _trade(s, u, "WATCH", closed=NOW)
        s.add(UserTradeEvent(user_trade_id=t.id, event_type="WATCH_STOP_TOUCHED", event_timestamp=NOW))
    s.commit()
    out = watch_items(s, limit=999)
    assert WATCH_ITEMS_MAX == 12 and out.count("#") == WATCH_ITEMS_MAX
    assert len(out) < 4096


def test_counts_line_by_status_and_replay_marker_and_no_ids():
    s = _s()
    u = User(telegram_user_id=3)
    s.add(u)
    s.flush()
    a = _trade(s, u, "WATCH")
    _trade(s, u, "WATCH")
    _trade(s, u, "WATCH", closed=NOW)
    _trade(s, u, "PERSONAL")                      # not counted
    a.replay_marker_at = NOW
    s.commit()
    out = watch_items(s, limit=1)
    assert "حسب الحالة: CANCELLED=1، WATCHLIST=2، بعلامة إعادة: 1" in out
    assert out.count("#") == 1                     # only the one listed row carries an id


def test_counts_line_for_an_empty_table():
    assert "حسب الحالة: -، بعلامة إعادة: 0" in watch_items(_s())
