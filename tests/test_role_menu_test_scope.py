"""Package D: role-menu display is generalized to every private user.

The pre-D test-chat scope is gone: any private actor gets their own
role layout/native commands, owner operations stay owner-only, and a
group chat never receives a private role keyboard.
"""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telegram import BotCommandScopeChat, ReplyKeyboardRemove

from capitalguard.config import settings
from capitalguard.interfaces.telegram import role_menu as role


def _bot():
    return NS(id=12345, set_my_commands=AsyncMock(return_value=True),
              get_my_commands=AsyncMock(return_value=[]),
              send_message=AsyncMock())


@pytest.mark.asyncio
@pytest.mark.parametrize('scope', [None, 777])
async def test_every_private_actor_syncs_own_role_display(monkeypatch, scope):
    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_TEST_CHAT_ID', scope)
    monkeypatch.setattr(settings, 'TELEGRAM_ADMIN_CHAT_ID', '888')
    account = NS(is_active=True, user_type='ANALYST')
    monkeypatch.setattr(role, 'read_committed_account', lambda _: account)
    monkeypatch.setattr(role, '_record_scope', lambda *a, **k: None)
    bot = _bot()
    reply = AsyncMock()
    assert await role.sync_private_menu(bot, 888)
    await role.refresh_display(bot, 888, dispatch=reply)
    menu, markup = reply.await_args.args
    assert menu.owner and menu.analyst and markup is not None
    written = bot.set_my_commands.await_args.kwargs['scope']
    assert isinstance(written, BotCommandScopeChat) and written.chat_id == 888
    assert 'admin' in {c.command for c in bot.set_my_commands.await_args.args[0]}
    bot2 = _bot()
    await role.refresh_display(bot2, 777, notify=True)
    written2 = bot2.set_my_commands.await_args.kwargs['scope']
    assert isinstance(written2, BotCommandScopeChat) and written2.chat_id == 777
    assert 'admin' not in {c.command for c in bot2.set_my_commands.await_args.args[0]}
    assert bot2.send_message.await_args.kwargs['chat_id'] == 777


def test_baseline_keyboard_keeps_existing_admin_and_trader_shortcuts():
    from capitalguard.interfaces.telegram.commands import get_main_menu_keyboard

    legacy = [button.text for row in get_main_menu_keyboard(is_admin=True).keyboard for button in row]
    test = [button.text for row in get_main_menu_keyboard(is_admin=True, test_layout=True).keyboard for button in row]
    assert legacy[-1] == '🛠️ لوحة الإدارة' and '/mytrades' not in legacy and '/log' not in legacy
    assert test[0] == '/admin' and {'/mytrades', '/log'} <= set(test)


@pytest.mark.asyncio
@pytest.mark.parametrize('kind,uid', [('private', 888), ('group', 777)])
async def test_cancel_reply_removes_keyboard(kind, uid):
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
