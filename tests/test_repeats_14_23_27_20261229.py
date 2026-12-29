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


def test_27_face_identity_message_id_by_operation():
    # Behavior, not source text (reviewer HOLD 2026-12-29 11:38 Aden):
    # CREATE/REPLACE must yield None even with a standing card id present,
    # UPDATE/REPLY/CLOSE keep the standing card id.
    from capitalguard.application.services import publication_outbox_service as pos
    from capitalguard.infrastructure.db.models import PublicationDeliveryOperation as Op
    for operation in (Op.CREATE.value, Op.REPLACE.value, pos.REPLACE):
        assert pos.face_identity_message_id(operation, 555) is None
    for operation in (Op.UPDATE.value, Op.REPLY.value, Op.CLOSE.value):
        assert pos.face_identity_message_id(operation, 555) == 555
    # And None yields no t.me/c/.../<deleted> link for a username-less channel.
    from capitalguard.application.services.identity_service import IdentityService
    session = MagicMock()
    session.execute.return_value.first.return_value = (None, "قناة")
    session.execute.return_value.scalar_one_or_none.return_value = None
    identity = IdentityService.channel_face_identity(
        session, 1, -1001234567890,
        message_id=pos.face_identity_message_id(Op.REPLACE.value, 555))
    assert identity["channel_url"] is None


def _text_update(text):
    from datetime import datetime, timezone

    from telegram import Chat, Message, Update, User
    message = Message(
        message_id=1, date=datetime.now(timezone.utc),
        chat=Chat(id=7, type=Chat.PRIVATE),
        from_user=User(id=7, is_bot=False, first_name="t"), text=text)
    return Update(update_id=1, message=message)


def test_wallet_button_falls_through_prices_state():
    # Reviewer 2026-12-29 11:57 Aden: «محفظتي» during a stuck edit/prices
    # dialogue answered «مدخلات الأسعار غير صالحة» three times until
    # /cancel. Navigation presses must not match the prices state at all,
    # so the commands.py wallet handler (same group, registered later)
    # receives them; real price input still matches.
    from capitalguard.interfaces.telegram import conversation_handlers as ch
    from capitalguard.interfaces.telegram.keyboards import MAIN_MENU_NAV_TEXTS
    app = MagicMock()
    ch.register_conversation_handlers(app)
    conv = app.add_handler.call_args_list[0].args[0]
    conv._conversations[(7, 7)] = ch.AWAITING_PRICES
    for nav_text in MAIN_MENU_NAV_TEXTS:
        assert conv.check_update(_text_update(nav_text)) is None, nav_text
    assert conv.check_update(_text_update("90000 89000 91000")) is not None


def test_wallet_button_falls_through_log_input_state():
    app = MagicMock()
    lh.register_log_handler(app)
    conv = app.add_handler.call_args.args[0]
    conv._conversations[(7, 7)] = lh.LOG_AWAIT_INPUT
    assert conv.check_update(_text_update("📂 محفظتي")) is None
    assert conv.check_update(_text_update("BTCUSDT LONG 90000")) is not None
