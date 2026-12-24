from inspect import unwrap
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from capitalguard.config import settings
from capitalguard.infrastructure.db import uow
from capitalguard.interfaces.telegram import auth, commands
from capitalguard.interfaces.telegram.privacy_notice import NOTICE, UNAVAILABLE, privacy_cmd


def update(*, chat_type='private', callback=False):
    user = NS(id=123, first_name='Fixture', username='fixture')
    message = NS(reply_text=AsyncMock(), reply_html=AsyncMock())
    return NS(effective_user=user, effective_chat=NS(type=chat_type, id=123), effective_message=message,
              message=message, callback_query=NS(answer=AsyncMock(), from_user=user, delete_message=AsyncMock()) if callback else None)


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(settings, 'TELEGRAM_PRIVACY_NOTICE_ENABLED', True)
    monkeypatch.setattr(settings, 'TELEGRAM_WEB_APP_URL', 'https://capitalguard.example/')


@pytest.mark.asyncio
async def test_start_notice_is_delivered_before_uow_lookup_or_registration(monkeypatch, enabled):
    timeline = []
    request = update()
    request.message.reply_text.side_effect = lambda *a, **k: timeline.append('notice')
    session = NS(commit=Mock(), rollback=Mock(), info={})
    monkeypatch.setattr(uow, 'SessionScoped', Mock(side_effect=lambda: timeline.append('session') or session))
    monkeypatch.setattr(uow, 'UserRepository', Mock(return_value=NS(find_by_telegram_id=lambda _: timeline.append('lookup'))))
    account = NS(is_active=True, user_type=commands.UserType.TRADER)
    monkeypatch.setattr(commands, 'UserRepository', Mock(return_value=NS(find_or_create=lambda **_: timeline.append('create') or account)))
    monkeypatch.setattr(commands, '_check_channel_membership', AsyncMock(return_value=True))
    monkeypatch.setattr(commands, '_reply_with_menu', AsyncMock())
    await commands.start_cmd(request, NS(args=[]))
    assert timeline == ['notice', 'session', 'lookup', 'create']
    assert request.message.reply_text.await_args.args == (NOTICE,)
    button = request.message.reply_text.await_args.kwargs['reply_markup'].inline_keyboard[0][0]
    assert button.url == 'https://capitalguard.example/privacy'
    session.commit.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('condition', ['no-origin', 'send-failed', 'group'])
async def test_start_stops_before_db_when_notice_cannot_be_delivered(monkeypatch, enabled, condition):
    session = Mock(side_effect=AssertionError('must not open database session'))
    monkeypatch.setattr(uow, 'SessionScoped', session)
    request = update(chat_type='group' if condition == 'group' else 'private')
    if condition == 'no-origin':
        monkeypatch.setattr(settings, 'TELEGRAM_WEB_APP_URL', 'https://user:pass@capitalguard.example/?key=x')
    if condition == 'send-failed':
        request.message.reply_text.side_effect = RuntimeError('Fixture network failure')
        with pytest.raises(RuntimeError, match='Fixture network failure'):
            await commands.start_cmd(request, NS(args=[]))
    else:
        await commands.start_cmd(request, NS(args=[]))
        request.message.reply_text.assert_awaited_once()
        assert not request.message.reply_text.await_args.kwargs
        if condition == 'no-origin':
            assert request.message.reply_text.await_args.args == (UNAVAILABLE,)
    session.assert_not_called()


@pytest.mark.asyncio
async def test_deep_link_notice_precedes_existing_plan_handler(monkeypatch, enabled):
    request = update()
    timeline = []
    request.message.reply_text.side_effect = lambda *a, **k: timeline.append('notice')
    session = NS(commit=Mock(), info={})
    monkeypatch.setattr(uow, 'SessionScoped', Mock(return_value=session))
    monkeypatch.setattr(uow, 'UserRepository', Mock(return_value=NS(find_by_telegram_id=lambda _: None)))
    track = AsyncMock(side_effect=lambda *a: timeline.append('track'))
    monkeypatch.setattr(commands, '_start_linked_plan_monitor', track)
    await commands.start_cmd(request, NS(args=['track_plan_12']))
    assert timeline == ['notice', 'track']
    assert track.await_args.args[-1] == 'track_plan_12'


@pytest.mark.asyncio
async def test_verify_callback_without_account_redirects_and_does_not_register(monkeypatch, enabled):
    request = update(callback=True)
    repo = Mock()
    repo.find_by_telegram_id.return_value = None
    monkeypatch.setattr(commands, 'UserRepository', Mock(return_value=repo))
    membership = AsyncMock()
    monkeypatch.setattr(commands, '_check_channel_membership', membership)
    session = NS(commit=Mock())
    await unwrap(commands.verify_subscription_callback)(request, NS(), db_session=session)
    repo.find_by_telegram_id.assert_called_once_with(123)
    repo.find_or_create.assert_not_called()
    session.commit.assert_not_called()
    membership.assert_not_awaited()
    assert '/start' in request.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_existing_verify_sends_notice_before_activation(monkeypatch, enabled):
    request = update(callback=True)
    account = NS(is_active=False, user_type=commands.UserType.TRADER)
    repo = Mock()
    repo.find_by_telegram_id.return_value = account
    monkeypatch.setattr(commands, 'UserRepository', Mock(return_value=repo))
    request.message.reply_text.side_effect = lambda *a, **k: not account.is_active or pytest.fail('activated before notice')
    monkeypatch.setattr(commands, '_check_channel_membership', AsyncMock(return_value=True))
    monkeypatch.setattr(commands, '_dispatch_menu', AsyncMock())
    await unwrap(commands.verify_subscription_callback)(request, NS(bot=NS()), db_session=NS(commit=Mock()))
    request.message.reply_text.assert_awaited_once()
    assert account.is_active
    repo.find_or_create.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('callback', [False, True])
async def test_protected_command_redirects_missing_account_without_registering(monkeypatch, enabled, callback):
    repo = Mock()
    repo.find_by_telegram_id.return_value = None
    monkeypatch.setattr(auth, 'UserRepository', Mock(return_value=repo))
    downstream = AsyncMock()
    request = update(callback=callback)
    ctx = NS(user_data={})
    await auth.require_active_user(downstream)(request, ctx, db_session=object())
    repo.find_or_create.assert_not_called()
    downstream.assert_not_awaited()
    assert not ctx.user_data
    assert '/start' in request.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_privacy_command_is_read_only_and_opt_in(monkeypatch, enabled):
    request = update()
    await privacy_cmd(request, NS())
    request.message.reply_text.assert_awaited_once()
    handlers = []
    commands.register_commands(NS(add_handler=handlers.append))
    assert any('privacy' in getattr(handler, 'commands', ()) for handler in handlers)
    monkeypatch.setattr(settings, 'TELEGRAM_PRIVACY_NOTICE_ENABLED', False)
    handlers.clear()
    commands.register_commands(NS(add_handler=handlers.append))
    assert not any('privacy' in getattr(handler, 'commands', ()) for handler in handlers)


@pytest.mark.asyncio
async def test_release_adaptor_does_not_keep_empty_ptb_identity_records(monkeypatch, enabled):
    from capitalguard.interfaces.api.main import RedisPersistence
    redis = Mock()
    store = RedisPersistence(redis)
    await store.update_chat_data(123, {})
    await store.update_user_data(123, {})
    redis.hset.assert_not_called()
    assert redis.hdel.call_count == 2
    await store.update_chat_data(123, {'state': 'synthetic'})
    await store.update_user_data(123, {'state': 'synthetic'})
    assert redis.hset.call_count == 2
    monkeypatch.setattr(settings, 'TELEGRAM_PRIVACY_NOTICE_ENABLED', False)
    await store.update_chat_data(123, {})
    await store.update_user_data(123, {})
    assert redis.hset.call_count == 4
