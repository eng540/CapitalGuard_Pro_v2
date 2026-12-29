"""Navigation swallow pattern in the three handlers named 2026-12-29 12:43 Aden.

Same defect class as c21d3ed (creation/management/log): a main-menu
navigation press during an armed input dialogue must end that dialogue and
clean its armed keys, so a later typed/forwarded input cannot execute the
old action behind the navigation.

- channel_linking AWAITING_CHANNEL_FORWARD (forward-only): the label fell
  through to commands.py and navigated, but the link wait stayed armed; a
  later channel forward would link the channel with no confirmation.
- forward_parsing AWAIT_CORRECTION_VALUE (text, group 1): group-0 navigation
  already ran, then the correction handler also matched the label as typed
  input, deleted the message, and could store it as the edited field.
- historical_forwarding STAGING (declared session): the label navigated
  while the declared session stayed armed; a later forward meant as Direct
  intake would be staged into the old batch.

Callback-only states (unlink confirm, forward review) stay untouched: their
later explicit button press is itself the confirmation, as in c21d3ed.

Reviewer follow-up 2026-12-29 14:46 Aden, closing the item fully:
- Linking and STAGING are both group 0 and linking is registered first, so
  one navigation press taken by either dialogue must end both waits.
- A forwarded post whose text is exactly a menu label is intake, not a
  navigation press, in every navigation handler added here.
"""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from telegram import Chat, Message, MessageOriginChannel, Update, User
from telegram.ext import ConversationHandler

from capitalguard.interfaces.telegram import channel_linking_handler as cl
from capitalguard.interfaces.telegram import forward_parsing_handler as fp
from capitalguard.interfaces.telegram import historical_forwarding_handler as hf
from capitalguard.interfaces.telegram.keyboards import MAIN_MENU_NAV_TEXTS


def _text_update(text):
    message = Message(
        message_id=1, date=datetime.now(timezone.utc),
        chat=Chat(id=7, type=Chat.PRIVATE),
        from_user=User(id=7, is_bot=False, first_name="t"), text=text)
    return Update(update_id=1, message=message)


def _forward_update(text="BTCUSDT LONG 90000"):
    now = datetime.now(timezone.utc)
    message = Message(
        message_id=2, date=now, chat=Chat(id=7, type=Chat.PRIVATE),
        from_user=User(id=7, is_bot=False, first_name="t"),
        text=text,
        forward_origin=MessageOriginChannel(
            date=now, chat=Chat(id=-1009999999999, type="channel", title="T"),
            message_id=5))
    return Update(update_id=2, message=message)


def _handle(conv, update, ctx):
    checked = conv.check_update(update)
    assert checked is not None
    application = SimpleNamespace(bot=MagicMock(), job_queue=None)
    asyncio.run(conv.handle_update(update, application, checked, ctx))
    return checked


def test_nav_ends_channel_link_wait_later_forward_links_nothing(monkeypatch):
    app = MagicMock()
    cl.register_channel_linking_handler(app)
    link_conv, unlink_conv = (call.args[0] for call in app.add_handler.call_args_list)
    link_conv._conversations[(7, 7)] = cl.AWAITING_CHANNEL_FORWARD
    for nav_text in MAIN_MENU_NAV_TEXTS:
        checked = link_conv.check_update(_text_update(nav_text))
        assert checked is not None and checked[2].callback is cl.nav_exit_linking, nav_text
    # A real channel forward still reaches the linking handler.
    checked = link_conv.check_update(_forward_update())
    assert checked is not None and checked[2].callback is not cl.nav_exit_linking
    # Callback-only unlink confirm is untouched by navigation.
    unlink_conv._conversations[(7, 7)] = cl.AWAIT_UNLINK_CONFIRM
    assert unlink_conv.check_update(_text_update("📂 محفظتي")) is None

    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr(cl, "dispatch_main_menu_nav", dispatch)
    ctx = SimpleNamespace(user_data={cl.LAST_ACTIVITY_KEY: 123.0}, bot=AsyncMock())
    nav_update = _text_update("📂 محفظتي")
    _handle(link_conv, nav_update, ctx)
    assert (7, 7) not in link_conv._conversations
    assert ctx.user_data == {}
    dispatch.assert_awaited_once_with(nav_update, ctx)
    # The forward sent after navigation reaches no linking handler.
    assert link_conv.check_update(_forward_update()) is None


def test_nav_ends_forward_correction_later_number_edits_nothing():
    app = MagicMock()
    fp.register_forward_parsing_handlers(app)
    conv = app.add_handler.call_args_list[0].args[0]
    conv._conversations[(7, 7)] = fp.AWAIT_CORRECTION_VALUE
    for nav_text in MAIN_MENU_NAV_TEXTS:
        checked = conv.check_update(_text_update(nav_text))
        assert checked is not None and checked[2].callback is fp.nav_exit_parsing, nav_text
    checked = conv.check_update(_text_update("90000"))
    assert checked is not None and checked[2].callback is fp.correction_value_handler
    # Callback-only review state is untouched by navigation.
    conv._conversations[(7, 7)] = fp.AWAIT_REVIEW
    assert conv.check_update(_text_update("📂 محفظتي")) is None
    conv._conversations[(7, 7)] = fp.AWAIT_CORRECTION_VALUE

    ctx = SimpleNamespace(
        user_data={
            fp.EDITING_FIELD_KEY: "entry",
            fp.CURRENT_EDIT_DATA_KEY: {"asset": "BTCUSDT", "entry": 1},
            fp.ORIGINAL_PARSED_DATA_KEY: {"asset": "BTCUSDT"},
            fp.ORIGINAL_MESSAGE_ID_KEY: 9,
            fp.FORWARD_AUDIT_DATA_KEY: {"channel_info": {"title": "T"}},
            fp.PARSING_ATTEMPT_ID_KEY: 3,
            fp.RAW_FORWARDED_TEXT_KEY: "BTCUSDT LONG",
        },
        bot=AsyncMock())
    _handle(conv, _text_update("📂 محفظتي"), ctx)
    assert (7, 7) not in conv._conversations
    assert ctx.user_data == {}
    # The standing review card is retired, as on explicit cancel.
    ctx.bot.edit_message_text.assert_awaited_once()
    assert ctx.bot.edit_message_text.await_args.kwargs["message_id"] == 9
    assert ctx.bot.edit_message_text.await_args.kwargs["reply_markup"] is None
    # The number typed after navigation reaches no correction handler.
    assert conv.check_update(_text_update("90000")) is None


def test_nav_ends_historical_staging_later_forward_is_direct(monkeypatch):
    app = MagicMock()
    hf.register_historical_forwarding_handlers(app)
    conv = next(
        call.args[0] for call in app.add_handler.call_args_list
        if isinstance(call.args[0], ConversationHandler)
        and call.args[0].name == "historical_forwarding_intake")
    conv._conversations[(7, 7)] = hf.STAGING
    for nav_text in MAIN_MENU_NAV_TEXTS:
        checked = conv.check_update(_text_update(nav_text))
        assert checked is not None and checked[2].callback is hf.nav_exit_staging, nav_text

    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr(hf, "dispatch_main_menu_nav", dispatch)
    ctx = SimpleNamespace(
        user_data={
            hf.BATCH_KEY: 42,
            hf.STAGING_DECLARED_KEY: True,
            hf.AUTO_BATCH_KEY: 43,
        },
        bot=AsyncMock())
    assert hf.staging_session_declared(ctx) is True
    nav_update = _text_update("📂 محفظتي")
    _handle(conv, nav_update, ctx)
    assert (7, 7) not in conv._conversations
    # Declared staging is disarmed; an auto (Direct) batch is never cleared.
    assert ctx.user_data == {hf.AUTO_BATCH_KEY: 43}
    dispatch.assert_awaited_once_with(nav_update, ctx)
    # A forward after navigation is no longer captured by the old batch:
    # the single entry handler routes it to Direct intake.
    assert hf.staging_session_declared(ctx) is False


def _linking_and_staging_conversations():
    app = MagicMock()
    cl.register_channel_linking_handler(app)
    link_conv, unlink_conv = (call.args[0] for call in app.add_handler.call_args_list)
    app = MagicMock()
    hf.register_historical_forwarding_handlers(app)
    staging_conv = next(
        call.args[0] for call in app.add_handler.call_args_list
        if isinstance(call.args[0], ConversationHandler)
        and call.args[0].name == "historical_forwarding_intake")
    return link_conv, unlink_conv, staging_conv


def _both_armed_ctx(link_conv, unlink_conv, staging_conv):
    link_conv._conversations[(7, 7)] = cl.AWAITING_CHANNEL_FORWARD
    staging_conv._conversations[(7, 7)] = hf.STAGING
    return SimpleNamespace(
        user_data={
            cl.LAST_ACTIVITY_KEY: 123.0,
            hf.BATCH_KEY: 42,
            hf.STAGING_DECLARED_KEY: True,
            hf.AUTO_BATCH_KEY: 43,
        },
        bot=AsyncMock(),
        # Registration order in handlers.py: linking before staging, both
        # group 0, so group 0 runs linking's handler alone for one press.
        application=SimpleNamespace(
            handlers={0: [link_conv, unlink_conv, staging_conv]}),
    )


def test_one_nav_press_ends_linking_and_staging_together(monkeypatch):
    link_conv, unlink_conv, staging_conv = _linking_and_staging_conversations()
    ctx = _both_armed_ctx(link_conv, unlink_conv, staging_conv)
    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr(cl, "dispatch_main_menu_nav", dispatch)

    nav_update = _text_update("📂 محفظتي")
    # Group 0 takes the first matching handler: linking's nav exit alone.
    checked = link_conv.check_update(nav_update)
    assert checked is not None and checked[2].callback is cl.nav_exit_linking
    _handle(link_conv, nav_update, ctx)

    # Both waits ended, not just the one that took the press; the auto
    # (Direct) batch is still never cleared.
    assert (7, 7) not in link_conv._conversations
    assert (7, 7) not in staging_conv._conversations
    assert ctx.user_data == {hf.AUTO_BATCH_KEY: 43}
    assert hf.staging_session_declared(ctx) is False
    dispatch.assert_awaited_once_with(nav_update, ctx)
    # A channel forward after navigation links nothing and is not staged.
    assert link_conv.check_update(_forward_update()) is None
    assert staging_conv.check_update(_forward_update()) is None


def test_staging_first_nav_press_also_ends_linking(monkeypatch):
    link_conv, unlink_conv, staging_conv = _linking_and_staging_conversations()
    ctx = _both_armed_ctx(link_conv, unlink_conv, staging_conv)
    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr(hf, "dispatch_main_menu_nav", dispatch)

    nav_update = _text_update("📂 محفظتي")
    checked = staging_conv.check_update(nav_update)
    assert checked is not None and checked[2].callback is hf.nav_exit_staging
    _handle(staging_conv, nav_update, ctx)

    assert (7, 7) not in staging_conv._conversations
    assert (7, 7) not in link_conv._conversations
    assert ctx.user_data == {hf.AUTO_BATCH_KEY: 43}
    dispatch.assert_awaited_once_with(nav_update, ctx)
    assert link_conv.check_update(_forward_update()) is None


def test_forwarded_menu_label_is_not_navigation():
    forwarded_label = _forward_update("📂 محفظتي")

    # Linking: the forwarded post still reaches the link handler it was
    # waiting for; it is not treated as a navigation press.
    link_conv, _unlink_conv, staging_conv = _linking_and_staging_conversations()
    link_conv._conversations[(7, 7)] = cl.AWAITING_CHANNEL_FORWARD
    checked = link_conv.check_update(forwarded_label)
    assert checked is not None
    assert checked[2].callback is not cl.nav_exit_linking
    assert getattr(checked[2].callback, "__wrapped__", None) is cl.received_channel_forward
    # The same label typed (not forwarded) is still navigation.
    checked = link_conv.check_update(_text_update("📂 محفظتي"))
    assert checked is not None and checked[2].callback is cl.nav_exit_linking

    # Staging: the forwarded label is not captured as navigation; the
    # single forward entry handler routes it by declared-session state.
    staging_conv._conversations[(7, 7)] = hf.STAGING
    assert staging_conv.check_update(forwarded_label) is None
    checked = staging_conv.check_update(_text_update("📂 محفظتي"))
    assert checked is not None and checked[2].callback is hf.nav_exit_staging

    # Correction value: neither navigation nor a typed correction value.
    app = MagicMock()
    fp.register_forward_parsing_handlers(app)
    conv = app.add_handler.call_args_list[0].args[0]
    conv._conversations[(7, 7)] = fp.AWAIT_CORRECTION_VALUE
    assert conv.check_update(forwarded_label) is None
    checked = conv.check_update(_text_update("📂 محفظتي"))
    assert checked is not None and checked[2].callback is fp.nav_exit_parsing
