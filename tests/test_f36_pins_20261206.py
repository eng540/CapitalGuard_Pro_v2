"""Pins for the #508 review notes: trigger removal, closed_at/open_size on the cancelled follower,
and the wiring from close_recommendation_async (not only the sync helper)."""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationStatusEnum, UserTrade, UserTradeStatus, UserTradeStatusEnum,
)
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from tests.test_em2_pending_cancel_20261206 import _lifecycle
from tests.test_reconcile_independent_session import registry  # noqa: F401


def _mk(s, user, rec_id, status, activated=False, open_size="100"):
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                  targets=[{"price": "120", "close_percent": 100.0}], status=status,
                  source_type="TRACKED_RECOMMENDATION", source_recommendation_id=rec_id,
                  activated_at=datetime.now(timezone.utc) if activated else None, open_size_percent=D(open_size))
    s.add(t)
    s.commit()
    return t


def test_cancelled_follower_loses_its_trigger_and_is_zeroed_and_stamped(db_session):
    s = db_session
    user = UserRepository(s).find_or_create(telegram_id=777060, first_name="P")
    w = _mk(s, user, 1, UserTradeStatus.WATCHLIST)
    p = _mk(s, user, 1, UserTradeStatus.PENDING_ACTIVATION)
    c = _mk(s, user, 1, UserTradeStatus.CANCELLED)
    a = _mk(s, user, 1, UserTradeStatus.ACTIVATED, activated=True)
    svc = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
    svc._notify_trade_event = AsyncMock()
    svc.alert_service = SimpleNamespace(remove_single_trigger=AsyncMock())
    asyncio.run(svc._sync_tracked_trades_from_recommendation(s, SimpleNamespace(id=1), "SOURCE_CLOSED", {"price": 110.0}, mode="AUTO"))
    s.commit()
    s.expire_all()
    removed = {call.args for call in svc.alert_service.remove_single_trigger.await_args_list}
    assert ("user_trade", w.id) in removed and ("user_trade", p.id) in removed
    assert ("user_trade", c.id) not in removed          # already terminal: untouched
    for t in (w, p):
        row = s.get(UserTrade, t.id)
        assert row.open_size_percent == D("0") and row.closed_at is not None
    assert s.get(UserTrade, c.id).closed_at is None


def test_close_recommendation_async_cancels_never_entered_followers(registry):
    s = registry()
    user = UserRepository(s).find_or_create(telegram_id=991060, first_name="W")
    rec = Recommendation(analyst_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                         targets=[{"price": "120", "close_percent": 100}], status=RecommendationStatusEnum.ACTIVE,
                         market="Futures", open_size_percent=D("100"))
    s.add(rec)
    s.commit()
    s.refresh(rec)
    watch = _mk(s, user, rec.id, UserTradeStatus.WATCHLIST, open_size="100")
    live = _mk(s, user, rec.id, UserTradeStatus.ACTIVATED, activated=True)
    life = _lifecycle(RecommendationRepository())
    asyncio.run(life.close_recommendation_async(rec.id, str(user.telegram_user_id), D("110"), s, reason="MANUAL_CLOSE"))
    s.expire_all()
    w = s.get(UserTrade, watch.id)
    assert w.status == UserTradeStatusEnum.CANCELLED and w.close_price is None and w.pnl_percentage is None
    l = s.get(UserTrade, live.id)
    assert l.status == UserTradeStatusEnum.CLOSED and l.close_price == D("110")
