"""Inventory cancellation replies before designing shared menu dispatch."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import ReplyKeyboardRemove
from telegram.ext import ConversationHandler

from capitalguard.interfaces.telegram import conversation_handlers as conv, role_menu


@pytest.mark.asyncio
@pytest.mark.parametrize('creation', [True, False])
async def test_text_cancel_ends_prompt_and_removes_keyboard_without_changing_native_menu(monkeypatch, creation):
    refresh = AsyncMock()
    clear = AsyncMock()
    monkeypatch.setattr(role_menu, 'refresh_display', refresh)
    monkeypatch.setattr(role_menu, 'clear_display', clear)
    reply = AsyncMock()
    update = SimpleNamespace(message=SimpleNamespace(reply_text=reply), callback_query=None)
    context = SimpleNamespace(user_data={conv.AWAITING_INPUT_KEY: 'pending', conv.LAST_INPUT_STATE_KEY: 'old',
                                        'unrelated': 'keep'}, bot=SimpleNamespace(edit_message_text=AsyncMock()))
    handler = conv.cancel_creation_handler if creation else conv.cancel_management_conversation
    assert await handler(update, context) == ConversationHandler.END
    assert context.user_data == {'unrelated': 'keep'}
    assert isinstance(reply.await_args.kwargs['reply_markup'], ReplyKeyboardRemove)
    refresh.assert_not_awaited()
    clear.assert_not_awaited()


@pytest.mark.asyncio
async def test_management_cancel_with_original_inline_message_does_not_remove_chat_keyboard():
    reply = AsyncMock()
    answer = AsyncMock()
    edit = AsyncMock()
    update = SimpleNamespace(message=SimpleNamespace(reply_text=reply), callback_query=SimpleNamespace(answer=answer))
    context = SimpleNamespace(user_data={conv.ORIGINAL_MESSAGE_CHAT_ID_KEY: 777,
                                        conv.ORIGINAL_MESSAGE_MESSAGE_ID_KEY: 501},
                              bot=SimpleNamespace(edit_message_text=edit))
    assert await conv.cancel_management_conversation(update, context) == ConversationHandler.END
    assert context.user_data == {}
    reply.assert_not_awaited()
    answer.assert_awaited_once()
    edit.assert_awaited_once_with(chat_id=777, message_id=501, text='❌ Operation cancelled.', reply_markup=None)


def _private_update(reply):
    return SimpleNamespace(message=SimpleNamespace(reply_text=reply), callback_query=None,
                           effective_chat=SimpleNamespace(type='private', id=777),
                           effective_user=SimpleNamespace(id=777))


@pytest.mark.asyncio
@pytest.mark.parametrize('creation', [True, False])
async def test_text_cancel_waits_behind_menu_and_removes_in_the_shared_order(monkeypatch, creation):
    import asyncio

    monkeypatch.setattr(role_menu, '_LOCKS', (asyncio.Lock(),))
    monkeypatch.setattr(role_menu, 'persisted_menu', lambda _: (role_menu.Menu(), True))
    slash = AsyncMock(return_value=True)
    monkeypatch.setattr(role_menu, '_set_native', slash)
    sink = []
    first_entered, allow_finish = asyncio.Event(), asyncio.Event()

    async def show(menu, markup):
        if not sink:
            first_entered.set()
            await allow_finish.wait()
        sink.append('menu')

    async def removal(text, *, reply_markup):
        assert isinstance(reply_markup, ReplyKeyboardRemove)
        sink.append('remove')

    handler = conv.cancel_creation_handler if creation else conv.cancel_management_conversation
    ctx = SimpleNamespace(user_data={conv.LAST_INPUT_STATE_KEY:'old'})
    first = asyncio.create_task(role_menu.refresh_display(None, 777, dispatch=show))
    await first_entered.wait()
    cancelled = asyncio.create_task(handler(_private_update(removal), ctx))
    await asyncio.sleep(0)
    assert not cancelled.done() and ctx.user_data == {} and sink == []
    allow_finish.set()
    await first
    assert await cancelled == ConversationHandler.END
    await role_menu.refresh_display(None, 777, dispatch=show)
    assert sink == ['menu', 'remove', 'menu'] and slash.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('creation', [True, False])
@pytest.mark.parametrize('where', ['waiting-for-lock', 'after-submission'])
async def test_cancel_finishes_cleanup_on_timeout_and_never_retries(monkeypatch, creation, where):
    import asyncio
    lock = asyncio.Lock()
    monkeypatch.setattr(role_menu, '_LOCKS', (lock,))
    monkeypatch.setattr(role_menu, '_CANCEL_DISPLAY_TIMEOUT_SECONDS', .03)
    calls = []

    async def slow_reply(*args, **kwargs):
        calls.append('submitted')
        await asyncio.Event().wait()

    if where == 'waiting-for-lock':
        await lock.acquire()
    try:
        context = SimpleNamespace(user_data={conv.AWAITING_INPUT_KEY:'old', conv.LAST_INPUT_STATE_KEY:'old'})
        handler = conv.cancel_creation_handler if creation else conv.cancel_management_conversation
        assert await asyncio.wait_for(handler(_private_update(slow_reply), context), timeout=1) == ConversationHandler.END
        assert context.user_data == {}
        assert calls == ([] if where == 'waiting-for-lock' else ['submitted'])
        assert lock.locked() == (where == 'waiting-for-lock')
    finally:
        if where == 'waiting-for-lock':
            lock.release()


@pytest.fixture(autouse=True)
def _explicit_test_actor(monkeypatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, 'TELEGRAM_ROLE_MENU_TEST_CHAT_ID', 777)
