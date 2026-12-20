"""Owed after #608: three web user-trade commands and the web trade read model priced a Spot trade as Futures. They now use
user_trade_market(trade): the SOURCE recommendation's market for a tracked trade, else the stored market, else Futures."""
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services.web_command_service import WebCommandService
from capitalguard.infrastructure.db.models import Recommendation, UserTrade, UserTradeStatus
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.api.routers.webapp import _serialize_trade_read_model


def _trade(db_session, tid, ref, status, market):
    user = UserRepository(db_session).find_or_create(telegram_id=tid, first_name="Spot")
    user.is_active = True
    t = UserTrade(user_id=user.id, public_ref=ref, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
                  targets=[{"price": "110", "close_percent": 100}], status=status, market=market,
                  source_type="CONTINUUM_HANDOFF" if status == UserTradeStatus.PENDING_ACTIVATION else "FORWARD")
    db_session.add(t)
    db_session.commit()
    return t


def _prices():
    return SimpleNamespace(get_cached_price=AsyncMock(return_value=101.0))


def _lifecycle(trade):
    async def _ret(*_a, **_k):
        trade.close_price = Decimal("101")
        return trade
    async def _partial(_actor, _id, percent, _price, _session, **_kw):
        trade.open_size_percent -= percent
        return trade
    return SimpleNamespace(activate_pending_user_trade_async=AsyncMock(side_effect=_ret),
                           close_user_trade_async=AsyncMock(side_effect=_ret),
                           partial_close_user_trade_async=AsyncMock(side_effect=_partial))


@pytest.mark.asyncio
@pytest.mark.parametrize("market,expected", [("Spot", "Spot"), ("Futures", "Futures"), (None, "Futures")])
async def test_activation_close_and_partial_close_price_the_trades_own_market(db_session, market, expected):
    n = {"Spot": 1, "Futures": 2, None: 3}[market]
    svc = WebCommandService()
    p = _prices()
    t = _trade(db_session, 98100 + n, f"USR-9810{n}/T-0001", UserTradeStatus.PENDING_ACTIVATION, market)
    await svc.activate_continuum_user_trade(db_session, actor_telegram_id=98100 + n, public_ref=t.public_ref,
                                            idempotency_key=f"act-key-{n}", lifecycle_service=_lifecycle(t), price_service=p)
    t2 = _trade(db_session, 98110 + n, f"USR-9811{n}/T-0001", UserTradeStatus.ACTIVATED, market)
    await svc.close_user_trade(db_session, actor_telegram_id=98110 + n, public_ref=t2.public_ref,
                               idempotency_key=f"close-key-{n}", lifecycle_service=_lifecycle(t2), price_service=p)
    t3 = _trade(db_session, 98120 + n, f"USR-9812{n}/T-0001", UserTradeStatus.ACTIVATED, market)
    await svc.partial_close_user_trade(db_session, actor_telegram_id=98120 + n, public_ref=t3.public_ref, close_percent=Decimal("25"),
                                       idempotency_key=f"part-key-{n}", lifecycle_service=_lifecycle(t3), price_service=p)
    assert [c.args[1] for c in p.get_cached_price.await_args_list] == [expected, expected, expected]


@pytest.mark.asyncio
async def test_tracked_trade_follows_its_source_recommendation_market(db_session):
    user = UserRepository(db_session).find_or_create(telegram_id=98131, first_name="Spot")
    user.is_active = True
    src = Recommendation(id=98131, public_ref="AN-098131/R-0001", analyst_id=user.id, asset="BTCUSDT", side="LONG", entry=100,
                         stop_loss=95, targets=[], market="Spot")
    db_session.add(src)
    db_session.flush()
    t = UserTrade(user_id=user.id, public_ref="USR-098131/T-0001", asset="BTCUSDT", side="LONG", entry=Decimal("100"),
                  stop_loss=Decimal("95"), targets=[], status=UserTradeStatus.ACTIVATED, market="Futures",   # old row: Futures key, Spot source
                  source_type="TRACKED_RECOMMENDATION", source_recommendation_id=src.id)
    db_session.add(t)
    db_session.commit()
    p = _prices()
    await WebCommandService().close_user_trade(db_session, actor_telegram_id=98131, public_ref=t.public_ref, idempotency_key="trk-key-1",
                                               lifecycle_service=_lifecycle(t), price_service=p)
    assert p.get_cached_price.await_args.args[1] == "Spot"


def test_web_read_model_reports_the_trades_market():
    mk = lambda m: UserTrade(id=1, user_id=1, public_ref="USR-1/T-1", asset="BTCUSDT", side="LONG", entry=100, stop_loss=95,
                             open_size_percent=100, targets=[], source_type="FORWARD", market=m, created_at=datetime(2026, 8, 21))
    assert _serialize_trade_read_model(mk("Spot"))["market"] == "Spot"
    assert _serialize_trade_read_model(mk("Futures"))["market"] == "Futures"
    assert _serialize_trade_read_model(mk(None))["market"] == "Futures"
