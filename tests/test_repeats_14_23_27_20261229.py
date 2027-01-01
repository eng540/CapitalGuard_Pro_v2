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
    # Complete preview: approve stands only with no blockers (cc524792
    # re-check); new_preview_state leaves order_type unset by design.
    preview["order_type"] = "LIMIT"
    preview["card_message_id"] = 99  # tracked duplicate, pressed is 2
    tsh.record_displayed_version(preview, 99)
    tsh.record_displayed_version(preview, 2, main=False)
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


def test_wallet_button_ends_prices_dialogue_not_parsed_as_prices():
    # Reviewer 2026-12-29 11:57 Aden: «محفظتي» during a stuck edit/prices
    # dialogue answered «مدخلات الأسعار غير صالحة» three times until
    # /cancel. Reviewer 12:46 Aden: navigation passing through is not
    # enough — the dialogue must end, not stay alive silently behind it.
    # Navigation presses match only the nav-exit handler (which ends the
    # dialogue and navigates); real price input still matches prices.
    from capitalguard.interfaces.telegram import conversation_handlers as ch
    from capitalguard.interfaces.telegram.keyboards import MAIN_MENU_NAV_TEXTS
    app = MagicMock()
    ch.register_conversation_handlers(app)
    conv = app.add_handler.call_args_list[0].args[0]
    conv._conversations[(7, 7)] = ch.AWAITING_PRICES
    for nav_text in MAIN_MENU_NAV_TEXTS:
        checked = conv.check_update(_text_update(nav_text))
        assert checked is not None and checked[2].callback is ch.nav_exit_creation, nav_text
    checked = conv.check_update(_text_update("90000 89000 91000"))
    assert checked is not None and checked[2].callback is ch.prices_handler


def test_wallet_button_ends_log_input_dialogue():
    app = MagicMock()
    lh.register_log_handler(app)
    conv = app.add_handler.call_args.args[0]
    conv._conversations[(7, 7)] = lh.LOG_AWAIT_INPUT
    checked = conv.check_update(_text_update("📂 محفظتي"))
    assert checked is not None and checked[2].callback is lh.nav_exit_log
    checked = conv.check_update(_text_update("BTCUSDT LONG 90000"))
    assert checked is not None and checked[2].callback is lh._accept_log_text


def test_nav_ends_partial_close_dialogue_number_after_executes_nothing(monkeypatch):
    # Reviewer HOLD 2026-12-29 12:46 Aden, exact scenario: percent entered
    # in partial_close_custom, user opens «محفظتي», then types any number
    # within 30 minutes — it executed a partial close with no confirmation.
    # Navigation must end the dialogue: state gone, armed keys cleaned,
    # prompt card retired, navigation dispatched, and a later number
    # matches nothing in the conversation (not executed, not swallowed).
    from capitalguard.interfaces.telegram import conversation_handlers as ch
    app = MagicMock()
    ch.register_conversation_handlers(app)
    conv = app.add_handler.call_args_list[1].args[0]
    assert conv.name == "partial_close_conversation"
    conv._conversations[(7, 7)] = ch.AWAIT_PARTIAL_PRICE
    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr(ch, "dispatch_main_menu_nav", dispatch)
    ctx = SimpleNamespace(
        user_data={
            ch.PARTIAL_CLOSE_REC_ID_KEY: 5,
            ch.PARTIAL_CLOSE_PERCENT_KEY: Decimal("30"),
            ch.ORIGINAL_MESSAGE_CHAT_ID_KEY: 7,
            ch.ORIGINAL_MESSAGE_MESSAGE_ID_KEY: 9,
            ch.AWAITING_INPUT_KEY: {"action": "edit"},
            ch.LAST_INPUT_STATE_KEY: {"action": "edit"},
        },
        bot=AsyncMock())
    nav_update = _text_update("📂 محفظتي")
    checked = conv.check_update(nav_update)
    assert checked is not None and checked[2].callback is ch.nav_exit_management
    application = SimpleNamespace(bot=MagicMock(), job_queue=None)
    asyncio.run(conv.handle_update(nav_update, application, checked, ctx))
    assert (7, 7) not in conv._conversations
    assert ctx.user_data == {}
    dispatch.assert_awaited_once_with(nav_update, ctx)
    ctx.bot.edit_message_text.assert_awaited_once_with(
        chat_id=7, message_id=9, text="❌ Operation cancelled.", reply_markup=None)
    # The number typed after navigation reaches no partial-close handler.
    assert conv.check_update(_text_update("90000")) is None


def test_nav_ends_every_text_input_state_consistently():
    # Every text-input state excluded from nav parsing in the previous
    # round now ends its dialogue on any main-menu nav label, while real
    # typed input still reaches its own handler. Callback-only states are
    # untouched: navigation falls through and the dialogue stays.
    from capitalguard.interfaces.telegram import conversation_handlers as ch
    from capitalguard.interfaces.telegram.keyboards import MAIN_MENU_NAV_TEXTS
    app = MagicMock()
    ch.register_conversation_handlers(app)
    creation, partial, user_trade = (
        call.args[0] for call in app.add_handler.call_args_list[:3])
    log_app = MagicMock()
    lh.register_log_handler(log_app)
    log_conv = log_app.add_handler.call_args.args[0]
    cases = [
        (creation, ch.AWAIT_TEXT_INPUT, ch.nav_exit_creation, "BTCUSDT LONG"),
        (creation, ch.AWAITING_ASSET, ch.nav_exit_creation, "BTCUSDT"),
        (creation, ch.AWAITING_PRICES, ch.nav_exit_creation, "90000 89000 91000"),
        (creation, ch.AWAIT_SIGNAL_TEXT, ch.nav_exit_creation, "BTCUSDT LONG"),
        (creation, ch.AWAITING_NOTES, ch.nav_exit_creation, "ملاحظة"),
        (partial, ch.AWAIT_PARTIAL_PERCENT, ch.nav_exit_management, "30"),
        (partial, ch.AWAIT_PARTIAL_PRICE, ch.nav_exit_management, "90000"),
        (user_trade, ch.AWAIT_USER_TRADE_CLOSE_PRICE, ch.nav_exit_management, "90000"),
        (log_conv, lh.LOG_AWAIT_INPUT, lh.nav_exit_log, "BTCUSDT LONG 90000"),
        (log_conv, lh.LOG_AWAIT_SHARES, lh.nav_exit_log, "50 50"),
    ]
    for conv, state, nav_callback, real_text in cases:
        conv._conversations[(7, 7)] = state
        for nav_text in MAIN_MENU_NAV_TEXTS:
            checked = conv.check_update(_text_update(nav_text))
            assert checked is not None and checked[2].callback is nav_callback, (
                conv.name, state, nav_text)
        checked = conv.check_update(_text_update(real_text))
        assert checked is not None and checked[2].callback is not nav_callback, (
            conv.name, state, real_text)
        conv._conversations.pop((7, 7), None)
    creation._conversations[(7, 7)] = ch.AWAITING_REVIEW
    assert creation.check_update(_text_update("📂 محفظتي")) is None


def test_main_menu_nav_dispatch_covers_all_labels(monkeypatch):
    from capitalguard.interfaces.telegram import commands, handler_flow
    from capitalguard.interfaces.telegram.keyboards import MAIN_MENU_NAV_TEXTS
    assert set(handler_flow._MAIN_MENU_NAV_TARGETS) == set(MAIN_MENU_NAV_TEXTS)
    portfolio = AsyncMock()
    monkeypatch.setattr(commands, "portfolio_command_entry", portfolio)
    ctx = SimpleNamespace(user_data={}, bot=AsyncMock())
    nav_update = _text_update("📂 محفظتي")
    assert asyncio.run(handler_flow.dispatch_main_menu_nav(nav_update, ctx)) is True
    portfolio.assert_awaited_once_with(nav_update, ctx)
    assert asyncio.run(
        handler_flow.dispatch_main_menu_nav(_text_update("90000"), ctx)) is False
    # A navigation failure never raises into the dialogue-ending caller.
    portfolio.side_effect = RuntimeError("down")
    assert asyncio.run(handler_flow.dispatch_main_menu_nav(nav_update, ctx)) is True
