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
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.infrastructure.db.models import (
    PublicationDelivery, PublishedMessage, Recommendation, RecommendationEvent, RecommendationStatusEnum,
    UserTrade, UserTradeEvent, UserTradeStatusEnum,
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


def _trade(s, user_id, rec_id, status):
    t = UserTrade(user_id=user_id, source_recommendation_id=rec_id, source_type="TRACKED_RECOMMENDATION",
                  asset="BTCUSDT", side="LONG", entry=D("60165"), stop_loss=D("59565"),
                  targets=[{"price": "60950", "close_percent": 100.0}],
                  status=status, open_size_percent=D("100"))
    s.add(t)
    s.commit()
    return t


def _cancelled_events(s, trade_id):
    s.expire_all()
    return s.query(UserTradeEvent).filter_by(user_trade_id=trade_id, event_type="SOURCE_CANCELLED").count()


def test_cancel_skips_activated_follower(registry):
    """A live (ACTIVATED) follower position is the follower's own: a source cancel must not
    liquidate or rewrite it (mirror-trading practice: cancellation covers pending copy
    instructions only)."""
    s = registry()
    user, rec = _pending_rec(s, 991010)
    trade = _trade(s, user.id, rec.id, UserTradeStatusEnum.ACTIVATED)
    life = _lifecycle(RecommendationRepository())
    asyncio.run(life.close_recommendation_async(rec.id, str(user.telegram_user_id), D("60000"), s, reason="MANUAL_CLOSE"))
    s.expire_all()
    t = s.get(UserTrade, trade.id)
    assert t.status == UserTradeStatusEnum.ACTIVATED and t.open_size_percent == D("100")
    assert _cancelled_events(s, trade.id) == 0


def test_cancel_skips_already_cancelled_follower(registry):
    """An already CANCELLED follower gets no duplicate event or notification."""
    s = registry()
    user, rec = _pending_rec(s, 991011)
    trade = _trade(s, user.id, rec.id, UserTradeStatusEnum.CANCELLED)
    life = _lifecycle(RecommendationRepository())
    asyncio.run(life.close_recommendation_async(rec.id, str(user.telegram_user_id), D("60000"), s, reason="MANUAL_CLOSE"))
    assert _cancelled_events(s, trade.id) == 0


def test_cancel_removes_source_trigger_and_queues_arabic_channel_reply(registry):
    s = registry()
    user, rec = _pending_rec(s, 991012)
    channel_id, post_id = -1001234000, 501
    life = _lifecycle(RecommendationRepository())
    life.outbox_service = PublicationOutboxService(life.repo, life.notifier)
    s.add(PublishedMessage(recommendation_id=rec.id, telegram_channel_id=channel_id, telegram_message_id=post_id))
    create, = life.outbox_service.enqueue_create_deliveries(s, rec.id, [channel_id])
    create.status, create.telegram_message_id = "SENT", post_id
    s.commit()

    asyncio.run(life.close_recommendation_async(rec.id, str(user.telegram_user_id), D("60000"), s, reason="MANUAL_CLOSE"))

    life.alert_service.remove_single_trigger.assert_any_await("recommendation", rec.id)
    reply = s.query(PublicationDelivery).filter_by(recommendation_id=rec.id, operation="CLOSE").one()
    assert reply.telegram_channel_id == channel_id
    assert reply.status == "PENDING"
    assert reply.payload_json["lifecycle_reply_to"] == post_id
    assert reply.payload_json["lifecycle_reply_create_id"] == create.id
    text = reply.payload_json["text"]
    assert "أُلغيت قبل التفعيل · لا دخول ولا نتيجة" in text and "#BTCUSDT" in text
    assert "لا دخول ولا نتيجة" in text and "\n" not in text
    assert "60000" not in text and "%" not in text and "النتيجة الكلية" not in text
    life.notifier.send_private_text.assert_not_called()


def test_cancel_covers_watchlist_follower_and_removes_its_trigger(registry):
    """Waffar backlog: a WATCHLIST follower cancels with the source, and its trigger is removed."""
    s = registry()
    user, rec = _pending_rec(s, 991020)
    trade = _trade(s, user.id, rec.id, UserTradeStatusEnum.WATCHLIST)
    life = _lifecycle(RecommendationRepository())
    asyncio.run(life.close_recommendation_async(rec.id, str(user.telegram_user_id), D("60000"), s, reason="MANUAL_CLOSE"))
    s.expire_all()
    t = s.get(UserTrade, trade.id)
    assert t.status == UserTradeStatusEnum.CANCELLED and t.pnl_percentage is None
    life.alert_service.remove_single_trigger.assert_any_await("user_trade", trade.id)
