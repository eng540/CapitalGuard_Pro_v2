"""Assert the additive connector is unreferenced by all app modules."""
import ast
from pathlib import Path
from unittest.mock import Mock

from capitalguard.interfaces.telegram.display_opt_in import DisplayOptIn, display_order_for


def test_compatibility_modules_are_not_connected_to_runtime():
    tree = Path(__file__).parents[1] / 'src' / 'capitalguard'
    modules = {'shared_display_lease', 'display_opt_in'}
    found = []
    for path in sorted(tree.rglob('*.py')):
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            if isinstance(node, ast.ImportFrom):
                names = [node.module or '', *(a.name for a in node.names)]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            else:
                continue
            if any(name.rsplit('.',1)[-1] in modules for name in names):
                found.append(path.relative_to(tree).as_posix())
    assert found == ['interfaces/telegram/display_opt_in.py']


def test_disabled_adapter_does_not_create_or_use_a_shared_sender():
    read = Mock(side_effect=AssertionError('disabled reader must not run'))
    engine = Mock()
    legacy = Mock()
    assert display_order_for(DisplayOptIn(engine=engine, read_generation=read), legacy) is legacy
    assert engine.mock_calls == read.mock_calls == legacy.mock_calls == []


import inspect
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize('reject_commands',[False, True])
async def test_legacy_startup_writes_only_default_commands_and_fails_visibly(monkeypatch,reject_commands):
    from capitalguard.interfaces.api import main
    from capitalguard.application.services import loop_freeze_watchdog

    async def no_background(*args):
        pass

    settings = NS(TELEGRAM_WEBHOOK_URL=None)
    bot = NS(username='synthetic', set_my_commands=AsyncMock(side_effect=RuntimeError('fake transport')
                                                              if reject_commands else None))
    api = NS(bot=bot, initialize=AsyncMock(), start=AsyncMock(), bot_data={}, add_error_handler=Mock())
    service = NS(build_triggers_index=AsyncMock(),start=Mock())
    monkeypatch.setattr(main.app,'state',NS(degraded_tasks=set(),background_tasks=set(),ready=False))
    monkeypatch.setattr(main,'settings',settings)
    monkeypatch.setenv('REDIS_URL','redis://fixture.invalid')
    monkeypatch.setattr(main.redis,'from_url',Mock(return_value=Mock()))
    monkeypatch.setattr(main,'validate_security_settings',Mock())
    monkeypatch.setattr(main,'validate_r5_noncommercial_controls',lambda: dict.fromkeys(
        ('billing_enabled','copy_trading_enabled','auto_trade_enabled','trade_live_enabled'),False))
    monkeypatch.setattr(loop_freeze_watchdog,'start_loop_freeze_watchdog',Mock())
    monkeypatch.setattr(main,'bootstrap_app',lambda **kw: api)
    monkeypatch.setattr(main,'build_services',lambda **kw: {'alert_service':service})
    monkeypatch.setattr(main,'register_all_handlers',Mock())
    monkeypatch.setattr(main,'auto_backup_loop',no_background)
    from capitalguard.application.services import pending_reminder_service
    monkeypatch.setattr(pending_reminder_service,'pending_reminder_loop',no_background)
    if reject_commands:
        with pytest.raises(RuntimeError,match='fake transport'):
            await main.on_startup()
    else:
        await main.on_startup()
    bot.set_my_commands.assert_awaited_once()
    assert bot.set_my_commands.await_args.kwargs == {}
    assert [item.command for item in bot.set_my_commands.await_args.args[0]] == ['newrec','myportfolio','pending','help']
    assert main.app.state.ready is not reject_commands
    assert api.start.await_count == int(not reject_commands)


@pytest.mark.asyncio
@pytest.mark.parametrize('subscribed',[False,True])
async def test_legacy_subscription_does_not_write_chat_slash_overrides(monkeypatch,subscribed):
    from telegram import InlineKeyboardMarkup, ReplyKeyboardMarkup
    from capitalguard.interfaces.telegram import commands
    from capitalguard.domain.entities import UserType

    account = NS(user_type=UserType.TRADER,is_active=False)
    bot = NS(send_message=AsyncMock(),set_my_commands=AsyncMock())
    old = InlineKeyboardMarkup([])
    callback = NS(from_user=NS(id=777,first_name='fixture'),answer=AsyncMock(),delete_message=AsyncMock(),
                  edit_message_text=AsyncMock(),message=NS(reply_markup=old))
    monkeypatch.setattr(commands,'_check_channel_membership',AsyncMock(return_value=subscribed))
    monkeypatch.setattr(commands,'UserRepository',lambda *a:NS(find_or_create=lambda **k:account))
    session = Mock()
    await inspect.unwrap(commands.verify_subscription_callback)(NS(callback_query=callback),NS(bot=bot),db_session=session)
    bot.set_my_commands.assert_not_awaited()
    if subscribed:
        assert isinstance(bot.send_message.await_args.kwargs['reply_markup'],ReplyKeyboardMarkup)
        session.commit.assert_called_once()
    else:
        bot.send_message.assert_not_awaited()
        assert callback.edit_message_text.await_args.kwargs['reply_markup'] is old
        session.commit.assert_not_called()
