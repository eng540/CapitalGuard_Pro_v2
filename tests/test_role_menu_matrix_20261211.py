"""Display rules, actual PTB routing and post-commit refresh without a live bot."""
import asyncio
import inspect
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.orm import Session
from telegram import Bot, Message, Update
from telegram.ext import CommandHandler

from capitalguard.config import settings
from capitalguard.interfaces.telegram import admin_commands as admin, commands as cmd, role_menu as menu


def _update(uid=777, kind='private'):
    message = NS(reply_html=AsyncMock(), reply_text=AsyncMock(), message_id=1)
    return NS(message=message, effective_message=message, effective_user=NS(id=uid, first_name='Test', username='test'),
              effective_chat=NS(id=uid, type=kind))


def _keys(markup):
    return {button.text for row in markup.keyboard for button in row}


@pytest.mark.parametrize('uid,kind,active,role,admin_key,analyst_key', [
    (777,'private',True,'ANALYST',True,True), (777,'private',True,'TRADER',True,False),
    (888,'private',True,'ANALYST',False,True), (888,'private',True,'TRADER',False,False),
    (777,'private',False,'ANALYST',True,False), (888,'private',False,'ANALYST',False,False),
    (777,'group',True,'ANALYST',False,False),
])
def test_role_matrix_native_and_directory(monkeypatch, uid, kind, active, role, admin_key, analyst_key):
    monkeypatch.setattr(settings, 'TELEGRAM_ADMIN_CHAT_ID', '777')
    state = menu.menu_for(_update(uid,kind), NS(is_active=active,user_type=role))
    keys = {x.command for x in menu.native_commands(state)}
    directory = menu.directory(state)
    assert ('admin' in keys) is admin_key
    assert ('newrec' in keys) is analyst_key
    assert ('/newrec' in directory) is analyst_key
    assert ('/log' in directory) is (active and kind == 'private')
    assert '/historical_forward_ingest' not in directory
    if kind != 'private':
        assert directory == menu.GROUP_GUIDE and keys == {'start','help'}


def test_no_owner_when_config_missing_or_group_id(monkeypatch):
    for raw in (None, '', '-777'):
        monkeypatch.setattr(settings, 'TELEGRAM_ADMIN_CHAT_ID', raw)
        assert not menu.menu_for(_update(), NS(is_active=True,user_type='TRADER')).owner


def test_emitted_admin_button_matches_actual_registered_numeric_private_guard(monkeypatch):
    monkeypatch.setattr(settings, 'TELEGRAM_ADMIN_CHAT_ID', '777')
    app = Mock()
    admin.register_admin_commands(app)
    handler = next(x.args[0] for x in app.add_handler.call_args_list
                   if isinstance(x.args[0], CommandHandler) and 'admin' in x.args[0].commands)
    markup = cmd.get_main_menu_keyboard(is_admin=True)
    text = markup.keyboard[0][0].text
    assert text == '/admin'
    bot = Bot('1234:fake')
    bot._bot_user = NS(username='fixture_bot')
    for uid, kind, accepted in [(777,'private',True),(888,'private',False),(777,'group',False)]:
        payload = {'message_id': 1, 'date': 1, 'chat': {'id': uid, 'type':kind}, 'text':text,
                   'entities':[{'type':'bot_command','offset':0,'length':len(text)}],
                   'from':{'id':uid,'first_name':'Fixture','is_bot':False}}
        msg = Message.de_json(payload, bot)
        assert bool(handler.check_update(Update(1, message=msg))) is accepted
    assert '/admin' not in _keys(cmd.get_main_menu_keyboard())


@pytest.mark.asyncio
@pytest.mark.parametrize('role,heading,opposite', [('ANALYST','محلل','متداول'),('TRADER','متداول','محلل')])
async def test_admin_renders_separate_actual_role_section(monkeypatch, role, heading, opposite):
    monkeypatch.setattr(settings, 'TELEGRAM_ADMIN_CHAT_ID', '777')
    monkeypatch.setattr(menu,'read_committed_account',lambda _uid:NS(is_active=True,user_type=role))
    update = _update()
    await admin.admin_panel_cmd(update,None)
    text = update.message.reply_html.await_args.args[0]
    assert f'دور الحساب: {heading}' in text and f'دور الحساب: {opposite}' not in text
    assert all(f'/{key}' in text for key in list(menu.ADMIN)[1:])
    assert ('/newrec' in text) is (role == 'ANALYST')


@pytest.mark.asyncio
async def test_group_directory_does_not_enter_db_backed_handler(monkeypatch):
    handler = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr(cmd,'_private_commands_cmd',handler)
    update = _update(kind='group')
    await cmd.commands_cmd(update,None)
    update.message.reply_text.assert_awaited_once_with(menu.GROUP_GUIDE)
    handler.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('entry,result',[('track_',None),('track_a',None),('track_21',{'success':False,'error':'missing'}),
     ('track_21',{'success':True,'asset':'BTCUSDT'})])
async def test_track_preserves_outcome_and_renders_owner_role(monkeypatch, entry, result):
    monkeypatch.setattr(settings,'TELEGRAM_ADMIN_CHAT_ID','777')
    monkeypatch.setattr(cmd,'_check_channel_membership',AsyncMock(return_value=True))
    monkeypatch.setattr(cmd,'UserRepository',lambda _:NS(find_or_create=lambda **__:NS(is_active=True,user_type='TRADER')))
    monkeypatch.setattr(menu,'read_committed_account',lambda _:NS(is_active=True,user_type='TRADER'))
    track = AsyncMock(return_value=result)
    monkeypatch.setattr(cmd,'get_service',lambda *_:NS(create_trade_from_recommendation=track))
    update = _update()
    ctx = NS(args=[entry],bot=NS(set_my_commands=AsyncMock(),get_my_commands=AsyncMock(return_value=[])))
    await inspect.unwrap(cmd.start_cmd)(update,ctx,db_session=None)
    text = update.message.reply_html.await_args.args[0]
    assert ('Invalid link' if result is None else 'Tracking Started' if result['success'] else 'missing') in text
    keys = _keys(update.message.reply_html.await_args.kwargs['reply_markup'])
    assert {'/admin','/mytrades','/log'} <= keys and '/channels' not in keys
    assert track.await_count == int(result is not None)


@pytest.mark.asyncio
async def test_sync_targets_existing_language_override_and_fails_safe_on_read():
    bot = NS(set_my_commands=AsyncMock(),get_my_commands=AsyncMock(return_value=[1]))
    def broken(_):
        raise RuntimeError
    assert not await menu.sync_private_menu(bot, 222, language='fr-CA', reload_account=broken)
    assert bot.set_my_commands.await_count == 4
    for call in bot.set_my_commands.await_args_list:
        assert {c.command for c in call.args[0]} == {'start','help'}
        assert call.kwargs['scope'].chat_id == 222
    assert {x.kwargs.get('language_code') for x in bot.set_my_commands.await_args_list} == {None,'ar','en','fr'}


@pytest.mark.asyncio
@pytest.mark.parametrize('commit',[False,True])
async def test_post_commit_refresh_only_for_target(monkeypatch, commit):
    sync = AsyncMock()
    monkeypatch.setattr(menu,'refresh_display',sync)
    bot = Mock()
    with Session() as session:
        session.begin()
        menu.queue_after_commit(session,bot,222)
        sync.assert_not_awaited()
        session.commit() if commit else session.rollback()
        await asyncio.sleep(0)
    if commit:
        sync.assert_awaited_once_with(bot,222,notify=True)
    else:
        sync.assert_not_awaited()


def test_inventory_matches_all_actual_registrations(monkeypatch):
    from telegram.ext import ApplicationBuilder, ConversationHandler
    from capitalguard.interfaces.telegram.handlers import register_all_handlers

    monkeypatch.setattr(settings, 'TELEGRAM_ADMIN_CHAT_ID', '777')
    app = ApplicationBuilder().token('1234:fake').build()
    register_all_handlers(app)
    names = set()
    def collect(h):
        if isinstance(h, CommandHandler):
            names.update(h.commands)
        if isinstance(h, ConversationHandler):
            for child in (*h.entry_points, *h.fallbacks, *(x for g in h.states.values() for x in g)):
                collect(child)
    for group in app.handlers.values():
        for handler in group:
            collect(handler)
    assert names == set(menu.SAFE | menu.PERSONAL | menu.COMMON | menu.ANALYST | menu.HISTORICAL
                        | menu.ADMIN | menu.OWNER_ACTIVE | menu.CONTEXTUAL)
    assert len(names) == 51


@pytest.mark.asyncio
@pytest.mark.parametrize('role', ['ANALYST','TRADER'])
async def test_portfolio_uses_fresh_role_not_cached_flag(monkeypatch, role):
    from capitalguard.interfaces.telegram import management_handlers as mh
    from capitalguard.domain.entities import UserType
    monkeypatch.setattr(mh,'SessionContext',lambda _:NS(touch=lambda: None))
    monkeypatch.setattr(mh.core_cache,'get',AsyncMock(return_value={'is_analyst': role != 'ANALYST'}))
    render = AsyncMock()
    monkeypatch.setattr(mh.PortfolioViews,'render_hub',render)
    await inspect.unwrap(mh.PortfolioController.show_hub)(_update(),None,None,NS(id=1,telegram_user_id=777,user_type=UserType[role]))
    assert render.await_args.kwargs['is_analyst'] is (role == 'ANALYST')


@pytest.mark.asyncio
async def test_telegram_menu_failure_does_not_block_start(monkeypatch):
    monkeypatch.setattr(cmd,'_check_channel_membership',AsyncMock(return_value=True))
    monkeypatch.setattr(cmd,'UserRepository',lambda _:NS(find_or_create=lambda **__:NS(is_active=True,user_type='TRADER')))
    update = _update()
    ctx = NS(args=[],bot=NS(set_my_commands=AsyncMock(side_effect=RuntimeError)))
    await inspect.unwrap(cmd.start_cmd)(update,ctx,db_session=None)
    assert 'تم تفعيل الوصول' in update.message.reply_html.await_args.args[0]


@pytest.mark.asyncio
async def test_admin_retains_owner_only_help_if_account_is_inactive(monkeypatch):
    monkeypatch.setattr(settings,'TELEGRAM_ADMIN_CHAT_ID','777')
    monkeypatch.setattr(menu,'read_committed_account',lambda _uid:NS(is_active=False,user_type='ANALYST'))
    update = _update()
    await admin.admin_panel_cmd(update,None)
    text = update.message.reply_html.await_args.args[0]
    assert '/backup' in text and '/grantaccess' in text
    assert '/historical_forward_start' not in text and 'دور الحساب' not in text


@pytest.mark.asyncio
@pytest.mark.parametrize('verified',[False,True])
async def test_onboarding_displays_current_role_only_after_success(monkeypatch, verified):
    monkeypatch.setattr(settings,'TELEGRAM_ADMIN_CHAT_ID','777')
    monkeypatch.setattr(cmd,'_check_channel_membership',AsyncMock(return_value=verified))
    account = NS(is_active=False, user_type='ANALYST')
    monkeypatch.setattr(menu,'read_committed_account',lambda _:account)
    monkeypatch.setattr(cmd,'UserRepository',lambda _:NS(find_or_create=lambda **__:account))
    bot = NS(set_my_commands=AsyncMock(),get_my_commands=AsyncMock(return_value=[]),send_message=AsyncMock())
    update = _update()
    update.callback_query = NS(from_user=update.effective_user, answer=AsyncMock(), delete_message=AsyncMock(),
                               edit_message_text=AsyncMock(),message=NS(reply_markup=None))
    session = Mock()
    await inspect.unwrap(cmd.verify_subscription_callback)(update,NS(bot=bot),db_session=session)
    if verified:
        assert {'/admin','/channels'} <= _keys(bot.send_message.await_args.kwargs['reply_markup'])
        assert account.is_active
        session.commit.assert_called_once()
    else:
        assert not account.is_active
        from telegram import ReplyKeyboardRemove
        assert {x.command for x in bot.set_my_commands.await_args.args[0]} == {'start','help'}
        assert isinstance(bot.send_message.await_args.kwargs['reply_markup'], ReplyKeyboardRemove)
        session.commit.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('channels',[[], [NS(title='Fixture channel',is_active=True)]])
async def test_empty_and_populated_channels_keep_same_owner_analyst_menu(monkeypatch, channels):
    monkeypatch.setattr(settings,'TELEGRAM_ADMIN_CHAT_ID','777')
    monkeypatch.setattr(menu,'read_committed_account',lambda _:NS(is_active=True,user_type='ANALYST'))
    monkeypatch.setattr(cmd,'ChannelRepository',lambda _:NS(list_by_analyst=lambda *_,**__:channels))
    bot = NS(set_my_commands=AsyncMock(),get_my_commands=AsyncMock(return_value=[]))
    update = _update()
    await inspect.unwrap(cmd.channels_cmd)(update,NS(bot=bot),db_session=None,db_user=NS(id=1,is_active=True,user_type='ANALYST'))
    args = update.message.reply_html.await_args
    assert {'/admin','/channels'} <= _keys(args.kwargs['reply_markup'])
    assert ('Fixture channel' in args.args[0]) == bool(channels)


@pytest.mark.asyncio
async def test_refresh_rechecks_committed_role_after_waiting_for_earlier_refresh(monkeypatch):
    lock_index = 530 % len(menu._LOCKS)
    locks = tuple(asyncio.Lock() for _ in menu._LOCKS)
    monkeypatch.setattr(menu,'_LOCKS',locks)
    account = NS(is_active=True,user_type='ANALYST')
    bot = NS(set_my_commands=AsyncMock(),get_my_commands=AsyncMock(return_value=[]))
    async with locks[lock_index]:
        task = asyncio.create_task(menu.sync_private_menu(bot,530,reload_account=lambda _:account))
        await asyncio.sleep(0)
        account.is_active = False
        bot.set_my_commands.assert_not_awaited()
    assert await task
    assert {cmd.command for cmd in bot.set_my_commands.await_args.args[0]} == {'start','help'}


@pytest.mark.asyncio
@pytest.mark.parametrize('active,role,expected,removed', [
    (True,'ANALYST','newrec',False), (True,'TRADER','mytrades',False),
    (False,'ANALYST',None,True), (True,'UNKNOWN',None,True),
])
async def test_committed_display_replaces_or_clears_both_surfaces(monkeypatch, active, role, expected, removed):
    from telegram import ReplyKeyboardRemove
    read = Mock(return_value=NS(is_active=active,user_type=role))
    monkeypatch.setattr(menu,'read_committed_account',read)
    monkeypatch.setattr(settings,'TELEGRAM_ADMIN_CHAT_ID','777')
    bot = NS(set_my_commands=AsyncMock(),get_my_commands=AsyncMock(return_value=[1]),send_message=AsyncMock())
    display, markup = await menu.refresh_display(bot,777,language='en',notify=True)
    assert read.call_count == 2
    assert all(call.args == (777,) for call in read.call_args_list)
    for call in bot.set_my_commands.await_args_list:
        offered = {x.command for x in call.args[0]}
        assert call.kwargs['scope'].chat_id == 777
        assert ('newrec' in offered) is (expected == 'newrec')
        assert ('mytrades' in offered) is (expected == 'mytrades')
    assert isinstance(markup, ReplyKeyboardRemove) is removed
    assert bot.send_message.await_args.kwargs['reply_markup'] is markup
    if not removed:
        assert '/admin' in _keys(markup)
    else:
        assert not display.analyst and not display.trader
        view = menu.directory(display)
        assert '<b>Analyst</b>' not in view and '<b>Trader</b>' not in view


@pytest.mark.asyncio
async def test_display_revalidates_persisted_role_before_rendering_instead_of_handler_snapshot(monkeypatch):
    monkeypatch.setattr(menu,'read_committed_account',lambda _:NS(is_active=True,user_type='TRADER'))
    update = _update()
    bot = NS(set_my_commands=AsyncMock(),get_my_commands=AsyncMock(return_value=[]))
    await inspect.unwrap(cmd._private_commands_cmd)(update,NS(bot=bot),None,NS(is_active=True,user_type='ANALYST'))
    args = update.message.reply_html.await_args
    assert '<b>Trader</b>' in args.args[0] and '/newrec' not in args.args[0]
    assert '/channels' not in _keys(args.kwargs['reply_markup'])
    assert 'mytrades' in {x.command for x in bot.set_my_commands.await_args.args[0]}


@pytest.mark.asyncio
async def test_inactive_menu_clears_keyboard_without_bypassing_existing_handler(monkeypatch):
    from telegram import ReplyKeyboardRemove
    monkeypatch.setattr(menu,'read_committed_account',lambda _:NS(is_active=False,user_type='ANALYST'))
    handler = AsyncMock()
    monkeypatch.setattr(cmd,'_private_commands_cmd',handler)
    update = _update(uid=888)
    bot = NS(set_my_commands=AsyncMock(), get_my_commands=AsyncMock(return_value=[]))
    await cmd.commands_cmd(update,NS(bot=bot))
    assert isinstance(update.message.reply_text.await_args.kwargs['reply_markup'],ReplyKeyboardRemove)
    handler.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('next_active', [False, True])
async def test_ordinary_reply_before_update_and_after_update_use_serial_display(monkeypatch, next_active):
    from telegram import ReplyKeyboardRemove
    account = NS(is_active=True, user_type='ANALYST')
    monkeypatch.setattr(menu, 'read_committed_account', lambda _: account)
    monkeypatch.setattr(menu, '_LOCKS', tuple(asyncio.Lock() for _ in menu._LOCKS))
    bot = NS(set_my_commands=AsyncMock(), get_my_commands=AsyncMock(return_value=[]))
    update = _update(uid=888)
    at_dispatch, finish_dispatch = asyncio.Event(), asyncio.Event()
    calls = []

    async def reply(text, *, reply_markup):
        if text == 'before':
            at_dispatch.set()
            await finish_dispatch.wait()
        calls.append((text, reply_markup))
    update.message.reply_html = reply

    ctx = NS(bot=bot)
    before = asyncio.create_task(cmd._reply_with_menu(update, ctx, 'before'))
    await at_dispatch.wait()
    account.is_active, account.user_type = next_active, 'TRADER'
    async def dispatch(_menu, markup):
        calls.append(('update', markup))
    change = asyncio.create_task(menu.refresh_display(bot, 888, dispatch=dispatch))
    await asyncio.sleep(0)
    assert calls == [] and not change.done()
    finish_dispatch.set()
    await asyncio.gather(before, change)
    await cmd._reply_with_menu(update, ctx, 'after')
    assert [label for label, _ in calls] == ['before', 'update', 'after']
    assert '/channels' in _keys(calls[0][1])
    for _, markup in calls[1:]:
        if next_active:
            assert '/mytrades' in _keys(markup) and '/channels' not in _keys(markup)
        else:
            assert isinstance(markup, ReplyKeyboardRemove)


@pytest.mark.asyncio
async def test_reply_uses_committed_display_after_intervening_menu_settings_await(monkeypatch):
    from telegram import ReplyKeyboardRemove
    account = NS(is_active=True, user_type='ANALYST')
    monkeypatch.setattr(menu, 'read_committed_account', lambda _: account)
    async def change_on_settings(*_, **__):
        account.is_active = False
    bot = NS(set_my_commands=AsyncMock(side_effect=change_on_settings), get_my_commands=AsyncMock(return_value=[]))
    update = _update(uid=888)
    await cmd._reply_with_menu(update, NS(bot=bot), 'ordinary reply')
    assert isinstance(update.message.reply_html.await_args.kwargs['reply_markup'], ReplyKeyboardRemove)
    assert {x.command for x in bot.set_my_commands.await_args.args[0]} == {'start','help'}
