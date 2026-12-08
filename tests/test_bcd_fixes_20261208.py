"""B: /watch_items answers a non-admin. C: /historical_channels lists a channel once. D: tracking a recommendation records the
source channel code (Channel has no `catalog`, the code comes from the channel_catalog row ensure_channel_catalog returns)."""
import asyncio
import inspect
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import Channel, ChannelCatalog, HistoricalShadowChannel, Recommendation, UserTrade, UserTradeEvent
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.telegram import admin_commands as ac
from capitalguard.interfaces.telegram import historical_forwarding_handler as hfh
from tests.test_plans_forward_meter_shadow_20261207 import _user, seeded  # noqa: F401
from tests.test_integration_flow import trade_service  # noqa: F401


def _upd(chat_id=1):
    return SimpleNamespace(effective_chat=SimpleNamespace(id=chat_id), message=SimpleNamespace(reply_text=AsyncMock()))


@pytest.mark.parametrize("admin_id", ["424242", None])
def test_watch_items_tells_a_non_admin_through_the_real_registration(monkeypatch, admin_id):
    from telegram import Chat, Message, Update, User
    from telegram.ext import Application, ExtBot
    from capitalguard.config import settings
    from capitalguard.interfaces.telegram.handlers import register_all_handlers
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", admin_id, raising=False)
    app = Application.builder().token("123456:TESTTOKEN").build()
    register_all_handlers(app)
    sent = []

    async def post(self, endpoint, data=None, *a, **k):
        sent.append((endpoint, str(data)))
        return {"message_id": 9, "date": 0, "chat": {"id": 777, "type": "private"}}
    monkeypatch.setattr(ExtBot, "_post", lambda self, endpoint, data=None, *a, **k: post(self, endpoint, data))
    me = User(id=1, first_name="b", is_bot=True, username="b")

    async def get_me(self, *a, **k):
        return me
    monkeypatch.setattr(ExtBot, "get_me", get_me)
    from datetime import datetime, timezone
    msg = Message(message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=777, type="private"), from_user=User(id=777, first_name="N", is_bot=False),
                  text="/watch_items", entities=[__import__("telegram").MessageEntity(type="bot_command", offset=0, length=12)])
    msg.set_bot(app.bot)

    async def go():
        async with app:
            app.bot._bot_user = me  # the patched get_me does not cache it; command matching reads bot.username
            await app.process_update(Update(update_id=1, message=msg))
    asyncio.run(go())
    assert any("sendMessage" in e and "للمشرف" in d for e, d in sent), sent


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


@pytest.mark.asyncio
async def test_notification_identity_context_reads_the_source_channel_code_from_the_catalog(seeded, trade_service):
    analyst = UserRepository(seeded).find_or_create(telegram_id=7611, first_name="An", user_type=UserType.ANALYST)
    trader = _user(seeded, 7612)
    seeded.commit()
    rec, _ = await trade_service.create_and_publish_recommendation_async(
        user_id=str(analyst.telegram_user_id), db_session=seeded, asset="BTCUSDT", side="LONG", order_type="LIMIT",
        entry=Decimal("60000"), stop_loss=Decimal("59000"), targets=[{"price": Decimal("61000"), "close_percent": 100.0}])
    ch = Channel(analyst_id=analyst.id, telegram_channel_id=-100778, title="Src2", is_active=True)
    cat = ChannelCatalog(public_ref="CH-X7", channel_code="CH-000778", telegram_channel_id=-100778, title="Src2", is_active=True)
    seeded.add_all([ch, cat])
    seeded.flush()
    seeded.get(Recommendation, rec.id).channel_id = ch.id
    seeded.commit()
    res = await trade_service.create_trade_from_recommendation(user_id=str(trader.telegram_user_id), rec_id=rec.id, db_session=seeded)
    trade = seeded.get(UserTrade, res["trade_id"])
    trade.watched_channel_id = None  # no watched-channel fallback: the code must come from the source channel's catalog row
    seeded.flush()
    seeded.expire(trade)
    assert trade_service.lifecycle_service._trade_identity_context(seeded, trade)["channel_code"] == "CH-000778"
