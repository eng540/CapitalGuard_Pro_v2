"""/active_users: one admin-only, read-only count for the flag-flip decision. Numbers only, no writes."""
import inspect
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.historical_inspect_service import active_user_counts
from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum, User, UserTrade, UserTradeStatus
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.infrastructure.db.models.parsing import ParsingAttempt

NOW = datetime.now(timezone.utc)


def _s():
    e = create_engine("sqlite://")
    Base.metadata.create_all(e)
    return sessionmaker(bind=e)()


def _u(s, tid):
    u = User(telegram_user_id=tid)
    s.add(u)
    s.flush()
    return u


def _rec(s, analyst, market, status):
    r = Recommendation(analyst_id=analyst.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                       targets=[{"price": "110"}], status=status, market=market)
    s.add(r)
    s.flush()
    if market is None:                                  # the column default would fill Futures: store a real NULL
        s.execute(Recommendation.__table__.update().where(Recommendation.id == r.id).values(market=None))
    return r


def _trade(s, user, created, rec=None):
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"), targets=[{"price": "110"}],
                  status=UserTradeStatus.WATCHLIST, tracking_kind="PERSONAL", created_at=created,
                  source_recommendation_id=rec.id if rec else None)
    s.add(t)


def test_counts_distinct_active_users_inside_the_window_only():
    s = _s()
    a, b, c, d = (_u(s, i) for i in (1, 2, 3, 4))
    s.add(ParsingAttempt(user_id=a.id, raw_content="x", created_at=NOW - timedelta(days=2)))
    s.add(ParsingAttempt(user_id=a.id, raw_content="y", created_at=NOW - timedelta(days=3)))     # same user twice: one
    s.add(ParsingAttempt(user_id=d.id, raw_content="old", created_at=NOW - timedelta(days=90)))  # outside the window
    _trade(s, b, NOW - timedelta(days=1))
    _trade(s, a, NOW - timedelta(days=1))                                                        # a is in both sets: one
    _trade(s, c, NOW - timedelta(days=60))                                                       # outside
    s.commit()
    out = active_user_counts(s, days=30)
    assert "مستخدمون نشطون (تحليل أو صفقة): 2" in out and "أرسلوا ما حُلِّل: 1" in out and "أنشأوا صفقة: 2" in out
    assert "إجمالي صفوف المستخدمين: 4" in out
    assert "(1 +" not in out and "telegram" not in out.lower()


def test_null_market_open_recommendations_count_their_analyst_and_trackers_once():
    s = _s()
    an, t1, t2, other = (_u(s, i) for i in (11, 12, 13, 14))
    r = _rec(s, an, None, RecommendationStatusEnum.ACTIVE)
    _rec(s, other, None, RecommendationStatusEnum.CLOSED)                       # closed: nobody is alerted
    _rec(s, other, "Spot", RecommendationStatusEnum.ACTIVE)                     # market known: not affected
    _trade(s, t1, NOW, rec=r)
    _trade(s, t2, NOW, rec=r)
    _trade(s, an, NOW, rec=r)                                                   # the analyst tracking their own: still one
    s.commit()
    out = active_user_counts(s)
    assert "توصيات مفتوحة بسوق NULL: 1، مستخدمون سيصلهم أول تنبيه: 3" in out


def test_analysts_count_even_without_trackers():
    s = _s()
    an1, an2, watcher = (_u(s, i) for i in (21, 22, 23))
    _rec(s, an1, None, RecommendationStatusEnum.PENDING)
    r2 = _rec(s, an2, None, RecommendationStatusEnum.ACTIVE)
    _trade(s, watcher, NOW, rec=r2)   # union of analysts and trackers, not one or the other
    s.commit()
    out = active_user_counts(s)
    assert "توصيات مفتوحة بسوق NULL: 2، مستخدمون سيصلهم أول تنبيه: 3" in out


def test_empty_db_and_no_writes():
    s = _s()
    out = active_user_counts(s)
    assert "نشطون (تحليل أو صفقة): 0" in out and "أول تنبيه: 0" in out
    assert s.query(User).count() == 0


def test_window_is_clamped():
    assert "365 يومًا" in active_user_counts(_s(), days=99999) and "1 يومًا" in active_user_counts(_s(), days=-5)


def test_command_is_registered_admin_only_and_read_only():
    from capitalguard.interfaces.telegram import admin_commands as a
    src = inspect.getsource(a)
    assert 'CommandHandler("active_users", active_users_cmd, filters=admin_filter)' in src
    body = inspect.getsource(a.active_users_cmd)
    assert "_is_admin(update.effective_chat.id)" in body and ".add(" not in body and ".commit(" not in body
