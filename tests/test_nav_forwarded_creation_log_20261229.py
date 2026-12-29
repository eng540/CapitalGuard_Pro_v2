"""Remaining nav swallow/arm pattern in creation/log (named 2026-12-29 ~14:55 Aden).

1. conversation_handlers._NAV (creation + management text states) and the
   two log nav handlers had no ~filters.FORWARDED exclusion, so a forwarded
   post whose text is exactly a main-menu label was treated as a navigation
   press and ended the dialogue. A forwarded label is intake, not a press;
   a typed label stays navigation. The forwarded label must not fall into
   the state's input handler either (_NOT_NAV already excludes it there).
2. Channel-linking / historical STAGING armed together with a creation or
   log dialogue (all group 0, each entered by its own command): one typed
   navigation press is taken by the creation/log dialogue alone, so it must
   end the other armed dialogues too instead of leaving them armed behind
   the navigation. Same mutual-ending pattern as linking<->staging.
"""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from telegram import Chat, Message, MessageOriginChannel, Update, User
from telegram.ext import CommandHandler, ConversationHandler

from capitalguard.interfaces.telegram import conversation_handlers as ch
from capitalguard.interfaces.telegram import log_handler as lh
from capitalguard.interfaces.telegram.keyboards import MAIN_MENU_NAV_TEXTS

NAV = "📂 محفظتي"


def _text_update(text):
    message = Message(
        message_id=1, date=datetime.now(timezone.utc),
        chat=Chat(id=7, type=Chat.PRIVATE),
        from_user=User(id=7, is_bot=False, first_name="t"), text=text)
    return Update(update_id=1, message=message)


def _forward_update(text):
    now = datetime.now(timezone.utc)
    message = Message(
        message_id=2, date=now, chat=Chat(id=7, type=Chat.PRIVATE),
        from_user=User(id=7, is_bot=False, first_name="t"), text=text,
        forward_origin=MessageOriginChannel(
            date=now, chat=Chat(id=-1009999999999, type="channel", title="T"),
            message_id=5))
    return Update(update_id=2, message=message)


def _creation_and_log_convs():
    app = MagicMock()
    ch.register_conversation_handlers(app)
    creation, partial, user_trade = (
        call.args[0] for call in app.add_handler.call_args_list[:3])
    log_app = MagicMock()
    lh.register_log_handler(log_app)
    return creation, partial, user_trade, log_app.add_handler.call_args.args[0]


def _named_conv(name):
    """Stand-in for a dialogue owned by another module: same registry shape
    (name, _conversations, timeout_jobs) the mutual ending operates on."""
    async def _noop(update, context):
        return ConversationHandler.END

    return ConversationHandler(
        entry_points=[CommandHandler("noop_entry", _noop)],
        states={0: [CommandHandler("noop_state", _noop)]},
        fallbacks=[], name=name, per_user=True, per_chat=True,
        per_message=False, persistent=False)


def test_forwarded_menu_label_is_not_navigation_in_creation_or_log():
    creation, partial, user_trade, log_conv = _creation_and_log_convs()
    cases = [
        (creation, ch.AWAIT_TEXT_INPUT, ch.nav_exit_creation),
        (creation, ch.AWAITING_ASSET, ch.nav_exit_creation),
        (creation, ch.AWAITING_PRICES, ch.nav_exit_creation),
        (creation, ch.AWAIT_SIGNAL_TEXT, ch.nav_exit_creation),
        (creation, ch.AWAITING_NOTES, ch.nav_exit_creation),
        (partial, ch.AWAIT_PARTIAL_PERCENT, ch.nav_exit_management),
        (partial, ch.AWAIT_PARTIAL_PRICE, ch.nav_exit_management),
        (user_trade, ch.AWAIT_USER_TRADE_CLOSE_PRICE, ch.nav_exit_management),
        (log_conv, lh.LOG_AWAIT_INPUT, lh.nav_exit_log),
        (log_conv, lh.LOG_AWAIT_SHARES, lh.nav_exit_log),
    ]
    for conv, state, nav_callback in cases:
        conv._conversations[(7, 7)] = state
        for nav_text in MAIN_MENU_NAV_TEXTS:
            # Forwarded label: not navigation, and not swallowed as input.
            assert conv.check_update(_forward_update(nav_text)) is None, (
                conv.name, state, nav_text)
            # Typed label stays navigation.
            checked = conv.check_update(_text_update(nav_text))
            assert checked is not None and checked[2].callback is nav_callback, (
                conv.name, state, nav_text)
        conv._conversations.pop((7, 7), None)


def test_forwarded_real_input_still_reaches_input_handlers():
    # No working function ended: states that accepted forwarded text before
    # still accept forwarded non-label text.
    creation, _, _, log_conv = _creation_and_log_convs()
    creation._conversations[(7, 7)] = ch.AWAITING_ASSET
    checked = creation.check_update(_forward_update("BTCUSDT"))
    assert checked is not None and checked[2].callback is ch.asset_handler
    log_conv._conversations[(7, 7)] = lh.LOG_AWAIT_INPUT
    checked = log_conv.check_update(_forward_update("BTCUSDT LONG 90000"))
    assert checked is not None and checked[2].callback is lh._accept_log_text


def _armed_registry(creation, log_conv):
    linking = _named_conv("channel_linking_conversation")
    staging = _named_conv("historical_forwarding_intake")
    for conv in (linking, staging):
        conv._conversations[(7, 7)] = 0
    job = MagicMock()
    staging.timeout_jobs[(7, 7)] = job
    handlers = [linking, staging, creation, log_conv]
    return linking, staging, job, SimpleNamespace(handlers={0: handlers})


def test_creation_nav_press_ends_linking_staging_and_log(monkeypatch):
    creation, _, _, log_conv = _creation_and_log_convs()
    linking, staging, job, application = _armed_registry(creation, log_conv)
    creation._conversations[(7, 7)] = ch.AWAITING_PRICES
    log_conv._conversations[(7, 7)] = lh.LOG_AWAIT_INPUT
    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr(ch, "dispatch_main_menu_nav", dispatch)
    ctx = SimpleNamespace(
        application=application, bot=AsyncMock(),
        user_data={
            "last_linking_activity": 123.0,
            "historical_forward_batch_id": 11,
            "historical_staging_declared": True,
            "frictionless_auto_batch_id": 22,
            lh.LOG_DRAFT_KEY: {"draft": True},
            ch.DRAFT_KEY: {"asset": "BTCUSDT"},
        })
    nav_update = _text_update(NAV)
    checked = creation.check_update(nav_update)
    assert checked is not None and checked[2].callback is ch.nav_exit_creation
    asyncio.run(creation.handle_update(
        nav_update, SimpleNamespace(bot=MagicMock(), job_queue=None),
        checked, ctx))
    for conv in (linking, staging, creation, log_conv):
        assert (7, 7) not in conv._conversations, conv.name
    job.schedule_removal.assert_called_once_with()
    # Every armed dialogue's keys cleaned; the auto (Direct) batch is not
    # the declared staging session and stays untouched.
    assert ctx.user_data == {"frictionless_auto_batch_id": 22}
    dispatch.assert_awaited_once_with(nav_update, ctx)


def test_log_nav_press_ends_linking_staging_and_creation(monkeypatch):
    creation, _, _, log_conv = _creation_and_log_convs()
    linking, staging, job, application = _armed_registry(creation, log_conv)
    creation._conversations[(7, 7)] = ch.AWAIT_TEXT_INPUT
    log_conv._conversations[(7, 7)] = lh.LOG_AWAIT_SHARES
    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr(lh, "dispatch_main_menu_nav", dispatch)
    ctx = SimpleNamespace(
        application=application, bot=AsyncMock(),
        user_data={
            "last_linking_activity": 123.0,
            "historical_forward_batch_id": 11,
            "historical_staging_declared": True,
            lh.LOG_DRAFT_KEY: {"draft": True},
            ch.DRAFT_KEY: {"asset": "BTCUSDT"},
            ch.AWAITING_INPUT_KEY: {"action": "edit"},
        })
    nav_update = _text_update(NAV)
    checked = log_conv.check_update(nav_update)
    assert checked is not None and checked[2].callback is lh.nav_exit_log
    asyncio.run(log_conv.handle_update(
        nav_update, SimpleNamespace(bot=MagicMock(), job_queue=None),
        checked, ctx))
    for conv in (linking, staging, creation, log_conv):
        assert (7, 7) not in conv._conversations, conv.name
    job.schedule_removal.assert_called_once_with()
    assert ctx.user_data == {}
    dispatch.assert_awaited_once_with(nav_update, ctx)


def test_nav_press_with_nothing_else_armed_cleans_nothing_else(monkeypatch):
    # Cleanup runs only for a dialogue that was actually armed: a staging
    # batch key with no live staging conversation is left alone, and the
    # press still navigates.
    creation, _, _, log_conv = _creation_and_log_convs()
    linking, staging, job, application = _armed_registry(creation, log_conv)
    linking._conversations.clear()
    staging._conversations.clear()
    staging.timeout_jobs.clear()
    creation._conversations[(7, 7)] = ch.AWAITING_PRICES
    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr(ch, "dispatch_main_menu_nav", dispatch)
    ctx = SimpleNamespace(
        application=application, bot=AsyncMock(),
        user_data={"historical_forward_batch_id": 11, ch.DRAFT_KEY: {}})
    nav_update = _text_update(NAV)
    checked = creation.check_update(nav_update)
    asyncio.run(creation.handle_update(
        nav_update, SimpleNamespace(bot=MagicMock(), job_queue=None),
        checked, ctx))
    assert (7, 7) not in creation._conversations
    assert ctx.user_data == {"historical_forward_batch_id": 11}
    dispatch.assert_awaited_once_with(nav_update, ctx)
