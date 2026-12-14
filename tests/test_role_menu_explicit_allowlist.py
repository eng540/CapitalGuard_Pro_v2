from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from capitalguard.config import Settings, settings
from capitalguard.interfaces.telegram import role_menu as role


@pytest.mark.parametrize('bad', ['[0]', '[-1]', '[true]', '["777"]', '{"777": true}'])
def test_allowlist_rejects_non_positive_or_non_integer_chat_ids(monkeypatch, bad):
    monkeypatch.setenv('TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS', bad)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_allowlist_defaults_empty_and_adds_only_explicit_positive_ids(monkeypatch):
    monkeypatch.delenv('TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS', raising=False)
    assert Settings(_env_file=None).TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS == frozenset()
    monkeypatch.setenv('TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS', '[777,888,777]')
    parsed = Settings(_env_file=None)
    assert parsed.TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS == {777, 888}
    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_TEST_CHAT_ID', 666)
    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS', parsed.TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS)
    assert [uid for uid in (666, 777, 888, 999, -777, '777', True) if role.is_test_menu_actor(uid)] == [666, 777, 888]
    assert not role.is_test_menu_update(NS(effective_user=NS(id=777), effective_chat=NS(type='group', id=777)))
    assert not role.is_test_menu_update(NS(effective_user=NS(id=777), effective_chat=NS(type='private', id=888)))


@pytest.mark.asyncio
async def test_provider_commands_target_only_each_positive_configured_test_chat(monkeypatch):
    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_TEST_CHAT_ID', 666)
    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS', frozenset({777, 888}))
    monkeypatch.setattr(role, 'read_committed_account', lambda uid: NS(is_active=True, user_type='ANALYST'))
    bot = NS(set_my_commands=AsyncMock(), get_my_commands=AsyncMock(return_value=[]), send_message=AsyncMock())
    for uid in (666, 777, 888, 999, -777):
        await role.refresh_display(bot, uid, notify=True)
    assert [call.kwargs['scope'].chat_id for call in bot.set_my_commands.await_args_list] == [666, 777, 888]
    assert [call.kwargs['chat_id'] for call in bot.send_message.await_args_list] == [666, 777, 888]
