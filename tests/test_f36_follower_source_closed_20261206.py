"""F-36: closing the source must not rewrite never-entered follower trades as CLOSED with a price and PnL."""
import asyncio
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository


def _svc():
    svc = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
    svc._notify_trade_event = AsyncMock()
    return svc


def _mk(s, user, status, activated=False):
    from datetime import datetime, timezone
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                  targets=[{"price": "120", "close_percent": 100.0}], status=status,
                  source_type="TRACKED_RECOMMENDATION", source_recommendation_id=1,
                  activated_at=datetime.now(timezone.utc) if activated else None,
                  open_size_percent=D("100") if activated else D("0"))
    s.add(t)
    s.commit()
    return t


def _close(s):
    asyncio.run(_svc()._sync_tracked_trades_from_recommendation(
        s, SimpleNamespace(id=1), "SOURCE_CLOSED", {"price": 110.0}, mode="AUTO"))
    s.commit()
    s.expire_all()


def test_never_entered_followers_are_cancelled_without_price_or_pnl(db_session):
    s = db_session
    user = UserRepository(s).find_or_create(telegram_id=777036, first_name="F36")
    ts = {st: _mk(s, user, st) for st in (UserTradeStatus.WATCHLIST, UserTradeStatus.PENDING_ACTIVATION)}
    _close(s)
    for t in ts.values():
        row = s.get(UserTrade, t.id)
        assert row.status == UserTradeStatus.CANCELLED
        assert row.close_price is None and row.pnl_percentage is None
        assert any(e.event_type == "SOURCE_CLOSED" for e in row.events)


def test_already_cancelled_follower_is_not_rewritten_or_given_an_event(db_session):
    s = db_session
    user = UserRepository(s).find_or_create(telegram_id=777037, first_name="F36b")
    t = _mk(s, user, UserTradeStatus.CANCELLED)
    _close(s)
    row = s.get(UserTrade, t.id)
    assert row.status == UserTradeStatus.CANCELLED
    assert row.close_price is None and row.pnl_percentage is None
    assert list(row.events) == []


def test_activated_follower_still_closes_at_the_source_price(db_session):
    s = db_session
    user = UserRepository(s).find_or_create(telegram_id=777038, first_name="F36c")
    t = _mk(s, user, UserTradeStatus.ACTIVATED, activated=True)
    _close(s)
    row = s.get(UserTrade, t.id)
    assert row.status == UserTradeStatus.CLOSED
    assert row.close_price == D("110")
    assert row.pnl_percentage is not None and row.pnl_percentage > 0
