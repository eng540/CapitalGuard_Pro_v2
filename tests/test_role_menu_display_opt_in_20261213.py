from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from telegram.ext import ConversationHandler

from capitalguard.interfaces.telegram.display_opt_in import DisplayOptIn, DisplayUnavailable, display_order_for
from tests.test_pg_locking import engine, pytestmark  # noqa: F401


def test_default_does_not_install_shared_order_or_read_generation():
    original = Mock()
    assert display_order_for(DisplayOptIn(), original) is original
    original.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('missing', ['connection','generation','generation_reader','stale','unknown','isolation'])
async def test_enabled_holds_all_display_paths_without_fallback(engine, monkeypatch, missing):
    from capitalguard.boot import build_services  # noqa: F401
    from capitalguard.interfaces.telegram import conversation_handlers as conv, role_menu

    pg = create_async_engine(engine.url.set(drivername='postgresql+psycopg'),
                             isolation_level='REPEATABLE READ' if missing=='isolation' else 'READ COMMITTED')
    local = Mock(side_effect=AssertionError('fallback is not allowed'))
    async def source(conn, uid):
        assert uid==777
        await conn.scalar(text('select pg_backend_pid()'))
        return {'stale':2,'unknown':None}.get(missing,3)
    cfg = DisplayOptIn(True,pg,3,source)
    if missing=='connection':
        cfg = replace(cfg,engine=None)
    elif missing=='generation':
        cfg = replace(cfg,generation=None)
    elif missing=='generation_reader':
        cfg = replace(cfg,read_generation=None)
    monkeypatch.setattr(role_menu,'_display_order',display_order_for(cfg,local))
    native = AsyncMock(return_value=True)
    monkeypatch.setattr(role_menu,'_set_native',native)
    bot = NS(send_message=AsyncMock())
    update = NS(message=NS(reply_text=AsyncMock()),effective_chat=NS(type='private',id=777),
                effective_user=NS(id=777),callback_query=None)
    try:
        with pytest.raises(DisplayUnavailable):
            await role_menu.sync_private_menu(bot,777)
        response = AsyncMock()
        with pytest.raises(DisplayUnavailable):
            await role_menu.refresh_display(bot,777,dispatch=response)
        with pytest.raises(DisplayUnavailable):
            await role_menu.refresh_display(bot,777,notify=True)
        with pytest.raises(DisplayUnavailable):
            await role_menu.clear_display(bot,777)
        for handler in (conv.cancel_creation_handler,conv.cancel_management_conversation):
            ctx=NS(user_data={conv.AWAITING_INPUT_KEY:'stale'})
            assert await handler(update,ctx)==ConversationHandler.END and ctx.user_data=={}
        assert not native.called and not response.called and not bot.send_message.called
        assert not update.message.reply_text.called and not local.called
        assert pg.pool.checkedout()==0
    finally:
        await pg.dispose()


@pytest.mark.asyncio
async def test_matching_generation_allows_all_paths_on_explicit_opt_in(engine,monkeypatch):
    from capitalguard.boot import build_services  # noqa: F401
    from capitalguard.interfaces.telegram import conversation_handlers as conv, role_menu

    pg=create_async_engine(engine.url.set(drivername='postgresql+psycopg'),isolation_level='READ COMMITTED')
    reads=[]
    async def source(conn,uid):
        reads.append((uid,await conn.scalar(text('select pg_backend_pid()'))))
        return 3
    monkeypatch.setattr(role_menu,'_display_order',display_order_for(DisplayOptIn(True,pg,3,source),Mock()))
    native=AsyncMock(return_value=True)
    monkeypatch.setattr(role_menu,'_set_native',native)
    bot=NS(send_message=AsyncMock())
    update=NS(message=NS(reply_text=AsyncMock()),effective_chat=NS(type='private',id=777),
              effective_user=NS(id=777),callback_query=None)
    try:
        assert await role_menu.sync_private_menu(bot,777,reload_account=lambda _: None)
        callback=AsyncMock()
        await role_menu.refresh_display(bot,777,dispatch=callback)
        await role_menu.refresh_display(bot,777,notify=True)
        await role_menu.clear_display(bot,777)
        for handler in (conv.cancel_creation_handler,conv.cancel_management_conversation):
            assert await handler(update,NS(user_data={}))==ConversationHandler.END
        assert len(reads)==6 and {r[0] for r in reads}=={777}
        assert native.await_count==4 and callback.await_count==1 and bot.send_message.await_count==2
        assert update.message.reply_text.await_count==2 and pg.pool.checkedout()==0
    finally:
        await pg.dispose()


@pytest.fixture(autouse=True)
def _explicit_test_actor(monkeypatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_TEST_CHAT_ID', 777)
