from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import MenuButtonCommands, MenuButtonWebApp, WebAppInfo

from capitalguard.interfaces.telegram.owner_web_app_menu import configure_owner_web_app_menu


URL = 'https://capitalguard-web-production.up.railway.app'
OWNER = 123456789


def entry(url=URL):
    return MenuButtonWebApp(text='Open CapitalGuard Web', web_app=WebAppInfo(url=url))


def bot_at_menu(*menus, chat_type='private', chat_id=OWNER):
    return SimpleNamespace(
        get_chat=AsyncMock(return_value=SimpleNamespace(type=chat_type, id=chat_id)),
        get_chat_menu_button=AsyncMock(side_effect=list(menus)),
        set_chat_menu_button=AsyncMock(return_value=True),
    )


@pytest.mark.asyncio
async def test_sets_only_owner_button_to_exact_web_origin_and_reads_back():
    bot = bot_at_menu(MenuButtonCommands(), entry())
    assert await configure_owner_web_app_menu(bot, URL + '/', OWNER)
    bot.get_chat.assert_awaited_once_with(OWNER)
    assert [call.kwargs for call in bot.get_chat_menu_button.await_args_list] == [{'chat_id': OWNER}] * 2
    bot.set_chat_menu_button.assert_awaited_once_with(chat_id=OWNER, menu_button=entry())


@pytest.mark.asyncio
async def test_correct_owner_menu_is_not_rewritten():
    bot = bot_at_menu(entry())
    assert await configure_owner_web_app_menu(bot, URL, OWNER)
    bot.get_chat_menu_button.assert_awaited_once_with(chat_id=OWNER)
    bot.set_chat_menu_button.assert_not_awaited()


@pytest.mark.parametrize('url, chat_id', [
    (None, None), (None, OWNER), (URL, None), (URL, 0),
    ('http://example.com', OWNER), ('https://user@example.com', OWNER),
    ('https://example.com:444', OWNER), ('https://example.com/webhook/telegram', OWNER),
    ('https://example.com/?', OWNER), ('https://example.com/#fragment', OWNER),
    ('https://127.0.0.1', OWNER), ('https://service.railway.internal', OWNER),
])
@pytest.mark.asyncio
async def test_missing_or_wrong_settings_leave_all_menus_alone(url, chat_id):
    bot = bot_at_menu()
    assert not await configure_owner_web_app_menu(bot, url, chat_id)
    bot.get_chat.assert_not_awaited()
    bot.set_chat_menu_button.assert_not_awaited()


@pytest.mark.parametrize('chat_type, chat_id', [('group', OWNER), ('private', OWNER + 1)])
@pytest.mark.asyncio
async def test_never_writes_an_unverified_chat(chat_type, chat_id):
    bot = bot_at_menu(chat_type=chat_type, chat_id=chat_id)
    assert not await configure_owner_web_app_menu(bot, URL, OWNER)
    bot.get_chat_menu_button.assert_not_awaited()
    bot.set_chat_menu_button.assert_not_awaited()


@pytest.mark.asyncio
async def test_mismatched_readback_is_not_success(caplog):
    bot = bot_at_menu(MenuButtonCommands(), entry('https://old.example.com'))
    assert not await configure_owner_web_app_menu(bot, URL, OWNER)
    assert 'verification_failed step=get_menu_readback reason=origin_mismatch' in caplog.text
    assert 'old.example.com' not in caplog.text
    assert URL not in caplog.text


@pytest.mark.asyncio
async def test_bot_error_is_nonfatal_and_details_are_not_logged(caplog):
    bot = bot_at_menu()
    bot.get_chat.side_effect = RuntimeError('private transport failure details')
    assert not await configure_owner_web_app_menu(bot, URL, OWNER)
    assert 'verification_failed step=get_chat reason=request_failed' in caplog.text
    assert 'private transport failure details' not in caplog.text
    bot.set_chat_menu_button.assert_not_awaited()


def test_production_uvicorn_config_emits_success_marker_without_enabling_http_trace():
    import os
    import subprocess
    import sys

    script = """
import asyncio
from logging.config import dictConfig
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock
from telegram import MenuButtonWebApp, WebAppInfo
from uvicorn.config import LOGGING_CONFIG
from capitalguard.interfaces.telegram.owner_web_app_menu import configure_owner_web_app_menu

dictConfig(LOGGING_CONFIG)
url = 'https://example.com'
bot = Obj(get_chat=AsyncMock(return_value=Obj(type='private', id=1)),
          get_chat_menu_button=AsyncMock(return_value=MenuButtonWebApp(text='Open CapitalGuard Web', web_app=WebAppInfo(url=url))))
assert asyncio.run(configure_owner_web_app_menu(bot, url, 1))
"""
    run = subprocess.run([sys.executable, '-c', script], env={**os.environ, 'PYTHONPATH': 'src'}, text=True, capture_output=True, check=True)
    assert 'telegram_owner_web_app_menu verified' in run.stderr
    assert 'https://example.com' not in run.stderr
