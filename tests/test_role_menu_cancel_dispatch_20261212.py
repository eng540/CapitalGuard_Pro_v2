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
