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
