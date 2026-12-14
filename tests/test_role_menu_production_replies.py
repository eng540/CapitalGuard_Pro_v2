from inspect import unwrap
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telegram import ReplyKeyboardRemove

from capitalguard.config import settings
from capitalguard.interfaces.telegram import commands, role_menu


@pytest.mark.asyncio
@pytest.mark.parametrize('uid,name,keys', [
    (701, 'ANALYST', {'/channels'}),
    (702, 'TRADER', {'/mytrades', '/log'}),
    (703, 'ANALYST', {'/admin', '/channels'}),
    (703, 'TRADER', {'/admin', '/mytrades', '/log'}),
])
async def test_any_active_private_actor_gets_own_layout_without_provider_write(monkeypatch, uid, name, keys):
    monkeypatch.setattr(settings, 'TELEGRAM_ADMIN_CHAT_ID', '703')
    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_TEST_CHAT_ID', 777)
    monkeypatch.setattr(commands, '_check_channel_membership', AsyncMock(return_value=True))
    account = NS(is_active=True, user_type=commands.UserType[name])
    monkeypatch.setattr(commands, 'UserRepository', lambda _: NS(find_or_create=lambda **kwargs: account))
    refresh = AsyncMock()
    monkeypatch.setattr(role_menu, 'refresh_display', refresh)
    reply = AsyncMock()
    user = NS(id=uid, first_name='Fixture', username='fixture')
    update = NS(effective_chat=NS(type='private', id=uid), effective_user=user, message=NS(reply_html=reply))
    await unwrap(commands.start_cmd)(update, NS(args=[]), db_session=None)
    keyboard = reply.await_args.kwargs['reply_markup'].keyboard
    assert {b.text for group in keyboard for b in group} & {'/channels', '/mytrades', '/log', '/admin'} == keys
    refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_cross_chat_has_no_role_markups_and_inactive_private_cannot_get_role_keyboard(monkeypatch):
    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_TEST_CHAT_ID', 777)
    refresh = AsyncMock()
    monkeypatch.setattr(role_menu, 'refresh_display', refresh)
    dispatch = AsyncMock()
    actor = NS(id=701)
    account = NS(is_active=False, user_type=commands.UserType.ANALYST)
    for groupish in (NS(type='group', id=701), NS(type='private', id=702)):
        await commands._dispatch_menu(NS(effective_chat=groupish, effective_user=actor), None, account, dispatch)
        assert dispatch.await_args.args == (role_menu.Menu(), None)
    await commands._dispatch_menu(NS(effective_chat=NS(type='private', id=701), effective_user=actor), None, account, dispatch)
    assert isinstance(dispatch.await_args.args[1], ReplyKeyboardRemove)
    refresh.assert_not_awaited()
