"""External role-menu writes must stay inside the approved positive test chat."""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.orm import Session
from telegram import BotCommandScopeChat

from capitalguard.config import settings
from capitalguard.interfaces.telegram import role_menu as role


@pytest.mark.asyncio
@pytest.mark.parametrize('scope', [None, 777])
async def test_only_opted_in_test_chat_can_sync_or_refresh_private_display(monkeypatch, scope):
    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_TEST_CHAT_ID', scope)
    monkeypatch.setattr(settings, 'TELEGRAM_ADMIN_CHAT_ID', '888')
    account = NS(is_active=True, user_type='ANALYST')
    monkeypatch.setattr(role, 'read_committed_account', lambda _: account)
    bot = NS(set_my_commands=AsyncMock(), get_my_commands=AsyncMock(return_value=[]), send_message=AsyncMock())
    non_test_reply = AsyncMock()
    assert not await role.sync_private_menu(bot, 888)
    await role.refresh_display(bot, 888, notify=True)
    await role.refresh_display(bot, 888, dispatch=non_test_reply)
    await role.clear_display(bot, 888)
    with Session() as session:
        with session.begin():
            role.queue_after_commit(session, bot, 888)
    assert non_test_reply.await_args.args[0].owner and non_test_reply.await_args.args[1] is None
    bot.set_my_commands.assert_not_awaited()
    bot.get_my_commands.assert_not_awaited()
    bot.send_message.assert_not_awaited()
    await role.refresh_display(bot, 777, notify=True)
    if scope is None:
        bot.set_my_commands.assert_not_awaited()
        bot.send_message.assert_not_awaited()
    else:
        written = bot.set_my_commands.await_args.kwargs['scope']
        assert isinstance(written, BotCommandScopeChat) and written.chat_id == 777
        assert 'admin' not in {c.command for c in bot.set_my_commands.await_args.args[0]}
        assert bot.send_message.await_args.kwargs['chat_id'] == 777


def test_baseline_keyboard_keeps_existing_admin_and_trader_shortcuts():
    from capitalguard.interfaces.telegram.commands import get_main_menu_keyboard

    legacy = [button.text for row in get_main_menu_keyboard(is_admin=True).keyboard for button in row]
    test = [button.text for row in get_main_menu_keyboard(is_admin=True, test_layout=True).keyboard for button in row]
    assert legacy[-1] == '🛠️ /admin' and '/mytrades' not in legacy and '/log' not in legacy
    assert test[0] == '/admin' and {'/mytrades', '/log'} <= set(test)


@pytest.mark.asyncio
@pytest.mark.parametrize('kind,uid', [('private', 888), ('group', 777)])
async def test_cancel_normal_chat_replies_directly_without_display_lock(monkeypatch, kind, uid):
    from telegram import ReplyKeyboardRemove

    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_TEST_CHAT_ID', 777)

    def unexpected_lock(*args, **kwargs):
        pytest.fail('normal chat must not acquire the test display lock')

    monkeypatch.setattr(role, '_display_order', unexpected_lock)
    reply = AsyncMock()
    update = NS(effective_chat=NS(type=kind, id=uid), effective_user=NS(id=uid), message=NS(reply_text=reply))
    await role.send_cancellation_reply(update, 'cancelled')
    assert reply.await_args.args == ('cancelled',)
    assert isinstance(reply.await_args.kwargs['reply_markup'], ReplyKeyboardRemove)


@pytest.mark.asyncio
async def test_non_test_admin_does_not_reread_menu_account(monkeypatch):
    from capitalguard.interfaces.telegram.admin_commands import admin_panel_cmd

    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_TEST_CHAT_ID', 777)
    monkeypatch.setattr(settings, 'TELEGRAM_ADMIN_CHAT_ID', '888')
    monkeypatch.setattr(role, 'read_committed_account', lambda *_: pytest.fail('unexpected account read'))
    reply = AsyncMock()
    update = NS(effective_chat=NS(type='private', id=888), effective_user=NS(id=888), message=NS(reply_html=reply))
    await admin_panel_cmd(update, None)
    text = reply.await_args.args[0]
    assert '/backup' in text and 'دور الحساب' not in text and 'أدوات التشغيل' not in text
