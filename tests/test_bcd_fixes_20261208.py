"""B: /watch_items answers a non-admin. C: /historical_channels lists a channel once. D: tracking a recommendation records the
source channel code (Channel has no `catalog`, the code comes from the channel_catalog row ensure_channel_catalog returns)."""
import asyncio
import inspect
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import Channel, ChannelCatalog, HistoricalShadowChannel, Recommendation, UserTradeEvent
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.telegram import admin_commands as ac
from capitalguard.interfaces.telegram import historical_forwarding_handler as hfh
from tests.test_plans_forward_meter_shadow_20261207 import _user, seeded  # noqa: F401
from tests.test_integration_flow import trade_service  # noqa: F401


def _upd(chat_id=1):
    return SimpleNamespace(effective_chat=SimpleNamespace(id=chat_id), message=SimpleNamespace(reply_text=AsyncMock()))


def test_watch_items_tells_a_non_admin_instead_of_staying_silent(monkeypatch):
    monkeypatch.setattr(ac, "_is_admin", lambda cid: False)
    u = _upd()
    asyncio.run(ac.watch_items_cmd(u, SimpleNamespace(args=[])))
    u.message.reply_text.assert_awaited_once()
    assert "للمشرف" in u.message.reply_text.await_args.args[0]


def test_historical_channels_lists_a_claimed_channel_once(db_session):
    db_session.add(ChannelCatalog(public_ref="CH-X1", channel_code="CH-000901", telegram_channel_id=-100901, title="Alpha", is_active=True))
    db_session.add(HistoricalShadowChannel(telegram_channel_id=-100901, title="Alpha", claim_status="UNCLAIMED"))
    db_session.add(HistoricalShadowChannel(telegram_channel_id=-100902, title="Beta", claim_status="UNCLAIMED"))
    db_session.flush()
    raw = inspect.unwrap(hfh.historical_channels_cmd)
    msg = SimpleNamespace(reply_text=AsyncMock())
    asyncio.run(raw(SimpleNamespace(message=msg), SimpleNamespace(user_data={}), db_session, SimpleNamespace(id=1)))
    text = msg.reply_text.await_args.args[0]
    assert text.count("-100901") == 1 and "CANONICAL" in text.split("\n")[1]
    assert text.count("-100902") == 1 and "UNCLAIMED" in text  # a channel known only as a shadow is still listed


@pytest.mark.asyncio
async def test_tracking_a_recommendation_records_the_source_channel_code(seeded, trade_service):
    analyst = UserRepository(seeded).find_or_create(telegram_id=7601, first_name="An", user_type=UserType.ANALYST)
    trader = _user(seeded, 7602)
    seeded.commit()
    rec, _ = await trade_service.create_and_publish_recommendation_async(
        user_id=str(analyst.telegram_user_id), db_session=seeded, asset="BTCUSDT", side="LONG", order_type="LIMIT",
        entry=Decimal("60000"), stop_loss=Decimal("59000"), targets=[{"price": Decimal("61000"), "close_percent": 100.0}])
    ch = Channel(analyst_id=analyst.id, telegram_channel_id=-100777, title="Src", is_active=True)
    seeded.add(ch)
    seeded.flush()
    seeded.get(Recommendation, rec.id).channel_id = ch.id
    seeded.commit()
    res = await trade_service.create_trade_from_recommendation(user_id=str(trader.telegram_user_id), rec_id=rec.id, db_session=seeded)
    assert res["success"] is True
    code = seeded.query(ChannelCatalog).filter_by(telegram_channel_id=-100777).one().channel_code
    assert res["channel_code"] == code and code.startswith("CH-")
    ev = seeded.query(UserTradeEvent).filter_by(user_trade_id=res["trade_id"], event_type="TRACKING_STARTED").one()
    assert ev.event_data["channel_code"] == code
