"""Owner-approved behaviour change (WATCH items): a tracked (WATCH) item's entry cannot be amended and it cannot be cancelled
manually. v4.1 is silent on both; the entry is the original signal's measured entry and a WATCH item ends only through its
named WATCH_* terminal events. REAL LifecycleService functions over a real database row (notifier and price sources are the
fixtures of test_trade_service). A personal row is unchanged."""
from decimal import Decimal

import pytest

from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatus
from capitalguard.infrastructure.db.repository import UserRepository
from tests.test_trade_service import (mock_market_data_service, mock_notifier, mock_price_service,  # noqa: F401
                                      trade_service_real_db)


pytestmark = pytest.mark.asyncio


def _row(db_session, tg, kind, status=UserTradeStatus.WATCHLIST):
    user = UserRepository(db_session).find_or_create(telegram_id=tg, first_name="W", is_active=True)
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
                  targets=[{"price": "110", "close_percent": 100}], status=status, tracking_kind=kind)
    db_session.add(t)
    db_session.commit()
    return user, t


async def test_a_watch_entry_cannot_be_amended(trade_service_real_db, db_session):
    user, t = _row(db_session, 96001, "WATCH")
    with pytest.raises(ValueError, match="WATCH"):
        await trade_service_real_db.update_pending_user_trade_entry_async(
            user_id=str(user.telegram_user_id), trade_id=t.id, new_entry=Decimal("101"), db_session=db_session)
    db_session.refresh(t)
    assert t.entry == Decimal("100") and db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).count() == 0


async def test_a_watch_item_cannot_be_cancelled_manually(trade_service_real_db, db_session):
    user, t = _row(db_session, 96002, "WATCH")
    with pytest.raises(ValueError, match="WATCH"):
        await trade_service_real_db.lifecycle_service.cancel_pending_user_trade_async(str(user.telegram_user_id), t.id, db_session)
    db_session.refresh(t)
    assert t.status == UserTradeStatus.WATCHLIST and db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).count() == 0


async def test_a_terminally_cancelled_watch_item_is_not_silently_returned_either(trade_service_real_db, db_session):
    user, t = _row(db_session, 96003, "WATCH", status=UserTradeStatus.CANCELLED)
    with pytest.raises(ValueError, match="WATCH"):
        await trade_service_real_db.lifecycle_service.cancel_pending_user_trade_async(str(user.telegram_user_id), t.id, db_session)


@pytest.mark.parametrize("kind", [None, "PERSONAL"])
async def test_a_personal_pending_trade_is_amended_and_cancelled_as_before(trade_service_real_db, db_session, kind):
    user, t = _row(db_session, 96010 + (kind == "PERSONAL"), kind, status=UserTradeStatus.PENDING_ACTIVATION)
    r = await trade_service_real_db.update_pending_user_trade_entry_async(
        user_id=str(user.telegram_user_id), trade_id=t.id, new_entry=Decimal("101"), db_session=db_session)
    assert r.entry == Decimal("101")
    c = await trade_service_real_db.lifecycle_service.cancel_pending_user_trade_async(str(user.telegram_user_id), t.id, db_session)
    assert c.status == UserTradeStatus.CANCELLED


# ---- the web layer: a WATCH ref is a WebCommandError (webapp.py:1457/:1539 turn it into a 409): the lifecycle ValueError is wrapped by _wrap_command_error, never a raw 500 ----
async def test_the_web_command_service_refuses_a_watch_ref_as_a_command_error(trade_service_real_db, db_session):
    from capitalguard.application.services.web_command_service import WebCommandError, WebCommandService
    user, t = _row(db_session, 96020, "WATCH")
    t.public_ref = "WREF-96020"
    db_session.commit()
    lifecycle = trade_service_real_db.lifecycle_service
    with pytest.raises(WebCommandError, match="Command rejected"):
        await WebCommandService().cancel_pending_user_trade(
            db_session, actor_telegram_id=96020, public_ref="WREF-96020", idempotency_key="key-cancel-0001", lifecycle_service=lifecycle)
    with pytest.raises(WebCommandError, match="Command rejected"):
        await WebCommandService().update_pending_user_trade_entry(
            db_session, actor_telegram_id=96020, public_ref="WREF-96020", entry=Decimal("101"), idempotency_key="key-amend-0001", lifecycle_service=lifecycle)
    db_session.refresh(t)
    assert t.entry == Decimal("100") and t.status == UserTradeStatus.WATCHLIST


async def test_the_web_command_service_still_cancels_a_personal_ref(trade_service_real_db, db_session):
    from capitalguard.application.services.web_command_service import WebCommandService
    user, t = _row(db_session, 96021, None, status=UserTradeStatus.PENDING_ACTIVATION)
    t.public_ref = "PREF-96021"
    db_session.commit()
    r = await WebCommandService().cancel_pending_user_trade(
        db_session, actor_telegram_id=96021, public_ref="PREF-96021", idempotency_key="key-ok-0001", lifecycle_service=trade_service_real_db.lifecycle_service)
    assert r["ok"] is True and r["status"] == "CANCELLED"
