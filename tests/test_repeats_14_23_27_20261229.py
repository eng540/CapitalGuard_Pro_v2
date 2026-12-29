"""Repeats 14+23+27 (reviewer 2026-12-29 11:22-11:24 Aden).

14: /log during its own review dialogue said "unknown command" and only
worked after /cancel. 23: a duplicate preview card stayed stale when the
shares choice edited the pressed card. 27: the replacement card linked to
the deleted standing card.
"""
import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from capitalguard.interfaces.telegram import log_handler as lh
from capitalguard.interfaces.telegram import text_signal_handler as tsh


def _preview():
    return tsh.new_preview_state(
        "BTCUSDT LONG 90000 89000 91000 92000",
        {"asset": "BTCUSDT", "side": "LONG", "market": "Futures",
         "order_type": "LIMIT", "entry": Decimal("90000"),
         "stop_loss": Decimal("89000"),
         "targets": [{"price": Decimal("91000"), "close_percent": None},
                     {"price": Decimal("92000"), "close_percent": None}]},
        1, None)


def test_14_log_conversation_allows_reentry():
    app = MagicMock()
    lh.register_log_handler(app)
    conv = app.add_handler.call_args.args[0]
    assert conv.allow_reentry is True


def test_23_new_preview_strips_superseded_card_buttons():
    previous = _preview()
    previous["card_message_id"] = 41
    preview = _preview()
    sent = SimpleNamespace(message_id=42)
    message = SimpleNamespace(
        chat_id=7, from_user=SimpleNamespace(id=7),
        reply_html=AsyncMock(return_value=sent), reply_text=AsyncMock())
    ctx = SimpleNamespace(
        user_data={tsh.PREVIEW_KEY: previous},
        bot=SimpleNamespace(edit_message_reply_markup=AsyncMock()))
    asyncio.run(tsh.send_creation_preview(message, ctx, preview))
    ctx.bot.edit_message_reply_markup.assert_awaited_once_with(
        chat_id=7, message_id=41, reply_markup=None)
    assert ctx.user_data[tsh.PREVIEW_KEY] is preview
    assert preview["card_message_id"] == 42


def test_23_shares_choice_syncs_duplicate_tracked_card():
    preview = _preview()
    preview["card_message_id"] = 99  # tracked duplicate, pressed is 2
    ctx = SimpleNamespace(
        user_data={tsh.PREVIEW_KEY: preview},
        bot=SimpleNamespace(edit_message_text=AsyncMock()))
    q = SimpleNamespace(
        data=f"txtrec:sh:as_written:{preview['pid']}", answer=AsyncMock(),
        edit_message_text=AsyncMock(), from_user=SimpleNamespace(id=1),
        message=SimpleNamespace(chat_id=1, message_id=2))
    asyncio.run(tsh.text_signal_callback(SimpleNamespace(callback_query=q), ctx))
    q.edit_message_text.assert_awaited_once()
    ctx.bot.edit_message_text.assert_awaited_once()
    assert ctx.bot.edit_message_text.await_args.kwargs["message_id"] == 99
    # Both cards now carry the post-choice keyboard (approve present).
    markup = ctx.bot.edit_message_text.await_args.kwargs["reply_markup"]
    callbacks = [b.callback_data for row in markup.inline_keyboard
                 for b in row if b.callback_data]
    assert any(c.startswith("txtrec:ok:") for c in callbacks)


def test_27_replacement_face_identity_has_no_deleted_card_link():
    # The outbox passes message_id=None for CREATE/REPLACE; identity then
    # yields no t.me/c/.../<old> link for a channel without username.
    import inspect

    from capitalguard.application.services import publication_outbox_service as pos
    src = inspect.getsource(pos)
    assert "message_id=(None if operation in (" in src
    from capitalguard.application.services.identity_service import IdentityService
    session = MagicMock()
    session.execute.return_value.first.return_value = (None, "قناة")
    session.execute.return_value.scalar_one_or_none.return_value = None
    identity = IdentityService.channel_face_identity(
        session, 1, -1001234567890, message_id=None)
    assert identity["channel_url"] is None
