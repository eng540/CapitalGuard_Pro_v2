import asyncio

import pytest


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
    assert any("sendMessage" in e and "لم يُنفَّذ أمر الإدارة" in d and "لمالك النظام وحده" in d for e, d in sent), sent
