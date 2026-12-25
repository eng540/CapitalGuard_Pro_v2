"""After /cancel ends the creation conversation, a tap on the old channel-picker buttons must not publish or create anything.

Real PTB handler tables and the real keyboard builder are used. Nothing is mocked in the routing path.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from telegram import Chat, Message, Update, User, CallbackQuery
from telegram.ext import Application, CallbackQueryHandler, ConversationHandler

from capitalguard.interfaces.telegram import conversation_handlers as ch
from capitalguard.interfaces.telegram import management_handlers as mh
from capitalguard.interfaces.telegram.handlers import register_all_handlers
from capitalguard.interfaces.telegram.keyboards import build_channel_picker_keyboard

UID = 9100002


def _app():
    app = Application.builder().token("123456:TESTTOKENNOTREAL").build()
    register_all_handlers(app)
    return app


def _picker_buttons():
    chans = [SimpleNamespace(telegram_channel_id=-1001, title="T", is_active=True)]
    kb = build_channel_picker_keyboard("tok123456789abcdef", chans, {-1001})
    return [b for row in kb.inline_keyboard for b in row]


def _cb_update(data):
    u = User(id=UID, first_name="t", is_bot=False)
    chat = Chat(id=UID, type="private")
    msg = Message(message_id=7, date=__import__("datetime").datetime.now(__import__("datetime").timezone.utc), chat=chat, from_user=u, text="x")
    cq = CallbackQuery(id="1", from_user=u, chat_instance="c", message=msg, data=data)
    return Update(update_id=2, callback_query=cq)


def _creation_conv(app):
    return next(h for h in app.handlers[0] if isinstance(h, ConversationHandler) and h.name == "recommendation_creation")


def _owner_of(app, upd):
    for group in sorted(g for g in app.handlers if g >= 0):  # group -1 is a non-owning observer
        for h in app.handlers[group]:
            if h.check_update(upd):
                return group, h
    return None, None


def test_stale_publish_selected_after_end_is_not_routed_to_the_picker():
    app = _app()
    conv = _creation_conv(app)
    conv._conversations.pop((UID, UID), None)  # state after /cancel returned END
    for b in _picker_buttons():
        if not b.callback_data or b.callback_data == "noop":
            continue
        group, h = _owner_of(app, _cb_update(b.callback_data))
        assert h is not conv
        assert not (isinstance(h, ConversationHandler))


def test_stale_pub_callback_lands_on_the_management_router_and_does_nothing():
    app = _app()
    conv = _creation_conv(app)
    conv._conversations.pop((UID, UID), None)
    publish = [b for b in _picker_buttons() if (b.callback_data or "").startswith("pub:cf:")][0]
    group, h = _owner_of(app, _cb_update(publish.callback_data))
    assert group == 1 and isinstance(h, CallbackQueryHandler)

    upd = _cb_update(publish.callback_data)
    query = MagicMock()
    query.data = publish.callback_data
    upd_ns = SimpleNamespace(callback_query=query)
    query.edit_message_text = AsyncMock()
    query.edit_message_reply_markup = AsyncMock()
    query.answer = AsyncMock()
    ctx = SimpleNamespace(user_data={}, bot_data={})
    with patch("capitalguard.application.services.creation_service.CreationService.create_and_publish_recommendation_async", new_callable=AsyncMock) as create:
        res = asyncio.run(mh.ActionRouter.dispatch(upd_ns, ctx, MagicMock(), SimpleNamespace(id=1)))
    assert res is None
    create.assert_not_called()
    query.edit_message_text.assert_not_called()
    query.edit_message_reply_markup.assert_not_called()


def test_live_conversation_still_owns_picker_callbacks():
    app = _app()
    conv = _creation_conv(app)
    conv._conversations[(UID, UID)] = ch.AWAITING_CHANNELS
    try:
        publish = [b for b in _picker_buttons() if (b.callback_data or "").startswith("pub:cf:")][0]
        _, h = _owner_of(app, _cb_update(publish.callback_data))
        assert h is conv
    finally:
        conv._conversations.pop((UID, UID), None)


def test_cancel_command_clears_draft_and_picker_keys_and_ends():
    ctx = SimpleNamespace(user_data={ch.DRAFT_KEY: {"token": "t"}, ch.CHANNEL_PICKER_KEY: {-1001}, ch.LAST_ACTIVITY_KEY_CREATION: 1})
    msg = MagicMock(); msg.reply_text = AsyncMock()
    upd = SimpleNamespace(message=msg)
    res = asyncio.run(ch.cancel_creation_handler(upd, ctx))
    assert res == ConversationHandler.END
    assert ch.DRAFT_KEY not in ctx.user_data and ch.CHANNEL_PICKER_KEY not in ctx.user_data
    msg.reply_text.assert_awaited_once()

