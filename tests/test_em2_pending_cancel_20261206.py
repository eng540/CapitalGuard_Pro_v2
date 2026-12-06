"""E-M2 (owner approved): a manual close of a PENDING recommendation that never activated is a
cancellation, not a market result: no exit price, no FINAL_CLOSE, no PnL; tracked followers
cancel with it (F-76 semantics). A system close reason keeps the existing FINAL_CLOSE path."""
import asyncio
import types
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationEvent, RecommendationStatusEnum, UserTrade, UserTradeStatusEnum,
)
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from tests.test_reconcile_independent_session import registry  # noqa: F401


def _pending_rec(s, tg):
    user = UserRepository(s).find_or_create(telegram_id=tg, first_name="E")
    rec = Recommendation(analyst_id=user.id, asset="BTCUSDT", side="LONG", entry=D("60165"),
                         stop_loss=D("59565"), targets=[{"price": "60950", "close_percent": 100}],
                         status=RecommendationStatusEnum.PENDING, market="Futures")
    s.add(rec)
    s.commit()
    s.refresh(rec)
    return user, rec


def _lifecycle(repo):
    svc = AlertService(MagicMock(), MagicMock(), repo, MagicMock())
    svc.schedule_rebuild_index = lambda: True
    svc.remove_single_trigger = AsyncMock(return_value=None)
    life = LifecycleService(repo=repo, notifier=MagicMock(), outbox_service=MagicMock())
    life.alert_service = svc
    return life


def _events(s, rec_id):
    s.expire_all()
    return [e.event_type for e in s.query(RecommendationEvent).filter_by(recommendation_id=rec_id)]


def test_manual_close_of_pending_is_cancel_not_result(registry):
    s = registry()
    user, rec = _pending_rec(s, 991001)
    trade = UserTrade(user_id=user.id, source_recommendation_id=rec.id, source_type="TRACKED_RECOMMENDATION",
                      asset="BTCUSDT", side="LONG", entry=D("60165"), stop_loss=D("59565"),
                      targets=[{"price": "60950", "close_percent": 100.0}],
                      status=UserTradeStatusEnum.PENDING_ACTIVATION, open_size_percent=D("100"))
    s.add(trade)
    s.commit()
    life = _lifecycle(RecommendationRepository())
    asyncio.run(life.close_recommendation_async(rec.id, str(user.telegram_user_id), D("60000"), s, reason="MANUAL_CLOSE"))
    s.expire_all()
    row = s.get(Recommendation, rec.id)
    assert row.status == RecommendationStatusEnum.CLOSED and row.exit_price is None
    types_ = _events(s, rec.id)
    assert "PENDING_CANCELLED" in types_ and "FINAL_CLOSE" not in types_
    t = s.get(UserTrade, trade.id)
    assert t.status == UserTradeStatusEnum.CANCELLED and t.pnl_percentage is None and t.close_price is None


def test_cancel_does_not_require_a_valid_price(registry):
    s = registry()
    user, rec = _pending_rec(s, 991002)
    life = _lifecycle(RecommendationRepository())
    asyncio.run(life.close_recommendation_async(rec.id, str(user.telegram_user_id), D("0"), s, reason="MANUAL_CLOSE"))
    s.expire_all()
    assert s.get(Recommendation, rec.id).status == RecommendationStatusEnum.CLOSED
    assert "PENDING_CANCELLED" in _events(s, rec.id)


def test_cancel_still_requires_ownership(registry):
    s = registry()
    user, rec = _pending_rec(s, 991003)
    UserRepository(s).find_or_create(telegram_id=991099, first_name="X")
    s.commit()
    life = _lifecycle(RecommendationRepository())
    with pytest.raises(ValueError, match="Access Denied"):
        asyncio.run(life.close_recommendation_async(rec.id, "991099", D("60000"), s, reason="MANUAL_CLOSE"))
    s.expire_all()
    assert s.get(Recommendation, rec.id).status == RecommendationStatusEnum.PENDING


def test_manual_close_of_active_records_final_close_unchanged(registry):
    s = registry()
    user, rec = _pending_rec(s, 991004)
    rec.status = RecommendationStatusEnum.ACTIVE
    s.commit()
    life = _lifecycle(RecommendationRepository())
    asyncio.run(life.close_recommendation_async(rec.id, str(user.telegram_user_id), D("61000"), s, reason="MANUAL_CLOSE"))
    s.expire_all()
    row = s.get(Recommendation, rec.id)
    assert row.status == RecommendationStatusEnum.CLOSED and row.exit_price == D("61000")
    assert "FINAL_CLOSE" in _events(s, rec.id) and "PENDING_CANCELLED" not in _events(s, rec.id)


def test_system_reason_on_pending_keeps_final_close_path(registry):
    s = registry()
    user, rec = _pending_rec(s, 991005)
    life = _lifecycle(RecommendationRepository())
    asyncio.run(life.close_recommendation_async(rec.id, None, D("59565"), s, reason="SL_HIT"))
    s.expire_all()
    row = s.get(Recommendation, rec.id)
    assert row.status == RecommendationStatusEnum.CLOSED and row.exit_price == D("59565")
    assert "FINAL_CLOSE" in _events(s, rec.id)
