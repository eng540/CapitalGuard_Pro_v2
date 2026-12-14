"""Exercise all chat-wide display surfaces with the actual connector injected offline."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from telegram import ReplyKeyboardRemove
from telegram.ext import ConversationHandler

from capitalguard.interfaces.telegram.shared_display_lease import display_lease, display_lock_key
from tests.test_pg_locking import engine, pytestmark  # noqa: F401


@pytest.mark.asyncio
async def test_identified_keyboard_paths_and_slash_sync_use_injected_connector(engine, monkeypatch):
    from capitalguard.boot import build_services  # noqa: F401
    from capitalguard.interfaces.telegram import conversation_handlers as conv, role_menu

    pg = create_async_engine(engine.url.set(drivername='postgresql+psycopg'))
    entered = []
    sends = []
    native = []

    @asynccontextmanager
    async def connector(uid):
        async with display_lease(pg,uid,seconds=1) as lease:
            entered.append((uid,await lease.scalar(text('select pg_backend_pid()'))))
            yield

    async def lock_is_held():
        async with pg.begin() as observer:
            assert await observer.scalar(text('select pg_backend_pid()')) != entered[-1][1]
            assert await observer.scalar(text('select pg_try_advisory_xact_lock(cast(:key as bigint))'), {'key':display_lock_key(777)}) is False

    async def fake_native(bot, uid, menu, language):
        await lock_is_held()
        native.append(uid)
        return True

    async def fake_send(label, markup):
        await lock_is_held()
        assert isinstance(markup,ReplyKeyboardRemove)
        sends.append(label)

    async def bot_send(*, chat_id, text, reply_markup):
        assert chat_id == 777
        await fake_send('bot', reply_markup)

    async def chat_send(message, *, reply_markup):
        await fake_send('text', reply_markup)

    async def callback(menu, markup):
        await fake_send('callback', markup)

    bot = NS(send_message=bot_send, edit_message_text=AsyncMock())
    update = NS(message=NS(reply_text=chat_send), effective_chat=NS(type='private',id=777),
                effective_user=NS(id=777), callback_query=None)
    state = NS(user_data={}, bot=bot)
    monkeypatch.setattr(role_menu, '_display_order', connector)
    monkeypatch.setattr(role_menu, 'persisted_menu', lambda *args: (role_menu.Menu(),True))
    monkeypatch.setattr(role_menu, '_set_native', fake_native)
    try:
        assert await role_menu.sync_private_menu(bot,777)
        await role_menu.refresh_display(bot,777,dispatch=callback)
        await role_menu.refresh_display(bot,777,notify=True)
        await role_menu.clear_display(bot,777)
        for cancel in (conv.cancel_creation_handler, conv.cancel_management_conversation):
            state.user_data[conv.LAST_INPUT_STATE_KEY] = 'stale'
            assert await cancel(update,state) == ConversationHandler.END and state.user_data == {}
        assert sends == ['callback','bot','bot','text','text'] and native == [777]*4
        assert len(entered)==6 and {uid for uid,_ in entered} == {777}
        state.user_data.update({conv.ORIGINAL_MESSAGE_CHAT_ID_KEY:777, conv.ORIGINAL_MESSAGE_MESSAGE_ID_KEY:601})
        assert await conv.cancel_management_conversation(update,state) == ConversationHandler.END
        bot.edit_message_text.assert_awaited_once()
        assert len(entered)==6 and len(sends)==5
        async with pg.begin() as observer:
            assert await observer.scalar(text('select pg_try_advisory_xact_lock(cast(:key as bigint))'), {'key':display_lock_key(777)}) is True
    finally:
        await pg.dispose()


@pytest.fixture(autouse=True)
def _explicit_test_actor(monkeypatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_TEST_CHAT_ID', 777)
