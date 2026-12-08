"""F-10: an error while mirroring a source close into a follower must reach the caller (so the source close rolls back
with it), never be swallowed and committed half-done."""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import lifecycle_service as ls
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository


def _svc():
    svc = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
    svc._notify_trade_event = AsyncMock()
    return svc


def _follower(s, tg):
    user = UserRepository(s).find_or_create(telegram_id=tg, first_name="F10")
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                  targets=[{"price": "120", "close_percent": 100.0}], status=UserTradeStatus.ACTIVATED,
                  source_type="TRACKED_RECOMMENDATION", source_recommendation_id=1,
                  activated_at=datetime.now(timezone.utc), open_size_percent=D("100"))
    s.add(t)
    s.commit()
    return t.id


def _sync(s):
    asyncio.run(_svc()._sync_tracked_trades_from_recommendation(
        s, SimpleNamespace(id=1), "SOURCE_CLOSED", {"price": 110.0}, mode="AUTO"))


def test_error_in_follower_mirroring_propagates_and_rolls_back(db_session, monkeypatch):
    s = db_session
    tid = _follower(s, 777101)

    def boom(*a, **k):
        raise RuntimeError("db write failed")
    monkeypatch.setattr(ls, "_close_fields", boom)
    with pytest.raises(RuntimeError):
        _sync(s)
    s.rollback()
    row = s.get(UserTrade, tid)
    assert row.status == UserTradeStatus.ACTIVATED and row.close_price is None and list(row.events) == []


def test_without_the_error_the_same_follower_closes(db_session):
    s = db_session
    tid = _follower(s, 777102)
    _sync(s)
    s.commit()
    s.expire_all()
    assert s.get(UserTrade, tid).status == UserTradeStatus.CLOSED
