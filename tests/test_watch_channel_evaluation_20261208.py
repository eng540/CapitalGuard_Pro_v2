"""M4.4: a personal read of how one user's WATCH items from one channel ended. Never public, never recomputes old reputation."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatus, WatchedChannel
from capitalguard.infrastructure.db.performance_repository import PerformanceRepository
from capitalguard.infrastructure.db.repository import UserRepository

PUB = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
EV = {"target": "WATCH_TARGET_REACHED", "stop": "WATCH_STOP_TOUCHED", "expired": "WATCH_EXPIRED"}


def _setup(db, tid):
    user = UserRepository(db).find_or_create(telegram_id=tid, first_name="E")
    ch = WatchedChannel(user_id=user.id, telegram_channel_id=-1000 - tid, channel_title="c")
    other = WatchedChannel(user_id=user.id, telegram_channel_id=-5000 - tid, channel_title="o")
    db.add_all([ch, other])
    db.commit()
    return user, ch, other


def _item(db, user, ch, kind=None, hours=2, extra=(), kind_col="WATCH", published=PUB):
    open_ = kind is None
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                  targets=[{"price": "110", "close_percent": 100.0}],
                  status=UserTradeStatus.WATCHLIST if open_ else UserTradeStatus.CANCELLED,
                  tracking_kind=kind_col, watched_channel_id=ch.id, original_published_at=published,
                  closed_at=None if open_ else PUB + timedelta(hours=hours))
    db.add(t)
    db.flush()
    if kind:
        db.add(UserTradeEvent(user_trade_id=t.id, event_type=EV[kind], event_data={}))
    for x in extra:
        db.add(UserTradeEvent(user_trade_id=t.id, event_type=x, event_data={}))
    db.commit()
    return t


def test_counts_rates_and_averages_over_resolved(db_session):
    u, ch, _ = _setup(db_session, 96001)
    for h in (1, 3):
        _item(db_session, u, ch, "target", hours=h)
    for _ in range(2):
        _item(db_session, u, ch, "stop", hours=4)
    for _ in range(6):
        _item(db_session, u, ch, "expired", hours=720)
    _item(db_session, u, ch)                                                    # open: shown, not in the rates
    r = PerformanceRepository(db_session).get_watched_channel_evaluation(u.id, ch.id)
    assert (r["total"], r["resolved"], r["target"], r["stop"], r["expired"], r["open"], r["partial"]) == (11, 10, 2, 2, 6, 1, 0)
    assert r["sufficient"] is True and (r["target_pct"], r["stop_pct"], r["expired_pct"]) == (20.0, 20.0, 60.0)
    assert r["avg_hours_to_target"] == 2.0 and r["avg_hours_to_stop"] == 4.0
    assert "unfilled" not in r


def test_nine_resolved_gives_no_numbers_ten_does(db_session):
    u, ch, _ = _setup(db_session, 96002)
    for _ in range(9):
        _item(db_session, u, ch, "target")
    r = PerformanceRepository(db_session).get_watched_channel_evaluation(u.id, ch.id)
    assert r["resolved"] == 9 and r["sufficient"] is False
    assert r["target_pct"] is None and r["stop_pct"] is None and r["avg_hours_to_target"] is None
    _item(db_session, u, ch, "stop")
    r = PerformanceRepository(db_session).get_watched_channel_evaluation(u.id, ch.id)
    assert r["sufficient"] is True and r["target_pct"] == 90.0


def test_other_channel_other_user_and_personal_rows_are_excluded(db_session):
    u, ch, other = _setup(db_session, 96003)
    u2, ch2, _ = _setup(db_session, 96004)
    _item(db_session, u, ch, "target")
    _item(db_session, u, other, "target")                                       # another channel of the same user
    _item(db_session, u2, ch2, "target")                                        # another user
    _item(db_session, u, ch, "target", kind_col=None)                           # a personal row of the same channel
    _item(db_session, u, ch, "target", kind_col="PERSONAL")                     # an explicit PERSONAL row of the same channel
    r = PerformanceRepository(db_session).get_watched_channel_evaluation(u.id, ch.id)
    assert r["total"] == 1 and r["target"] == 1
    assert PerformanceRepository(db_session).get_watched_channel_evaluation(u.id, ch2.id)["total"] == 0   # not their channel


def test_partial_rows_are_counted_apart_and_kept_out_of_the_rates(db_session):
    u, ch, _ = _setup(db_session, 96005)
    for _ in range(10):
        _item(db_session, u, ch, "target")
    _item(db_session, u, ch, "stop", extra=("WATCH_REPLAY_PARTIAL",))
    _item(db_session, u, ch, None, extra=("WATCH_REPLAY_PARTIAL",))
    r = PerformanceRepository(db_session).get_watched_channel_evaluation(u.id, ch.id)
    assert (r["total"], r["partial"], r["resolved"], r["stop"], r["open"], r["target_pct"]) == (12, 2, 10, 0, 0, 100.0)


def test_cancelled_by_another_route_and_missing_publish_time(db_session):
    u, ch, _ = _setup(db_session, 96006)
    t = _item(db_session, u, ch, "target", published=None)                      # no post time: counted, not averaged
    t2 = UserTrade(user_id=u.id, asset="X", side="LONG", entry=D("1"), stop_loss=D("0.5"), targets=[{"price": "2"}],
                   status=UserTradeStatus.CANCELLED, tracking_kind="WATCH", watched_channel_id=ch.id)
    db_session.add(t2)
    db_session.commit()                                                          # cancelled with no WATCH end event
    for _ in range(9):
        _item(db_session, u, ch, "target", hours=2)
    r = PerformanceRepository(db_session).get_watched_channel_evaluation(u.id, ch.id)
    assert r["total"] == 11 and r["resolved"] == 10 and r["avg_hours_to_target"] == 2.0


def test_empty_channel(db_session):
    u, ch, _ = _setup(db_session, 96007)
    r = PerformanceRepository(db_session).get_watched_channel_evaluation(u.id, ch.id)
    assert r["total"] == 0 and r["sufficient"] is False and r["target_pct"] is None
