"""Last navigation sequencing gap (reviewer 2026-12-29 15:02 Aden).

Group-0 registration order (handlers.py): channel linking, historical
STAGING, creation, partial close, user-trade close, log. PTB runs one
handler per group, so whichever armed dialogue takes a typed navigation
press must end every other armed named dialogue:

- Linking/STAGING take the press before creation/log/management, but
  their exits only ended each other, leaving creation/log (and the
  closes) armed behind the navigation.
- partial_close_conversation / user_trade_close_conversation were
  outside NAV_DIALOGUE_NAMES and nav_exit_management never called the
  mutual-ending helper, so a press taken by a close left every other
  dialogue armed, and a press taken by creation/log left an armed
  close behind it (a later typed number would execute the close).

One typed press must leave no named dialogue armed, whichever dialogue
takes it; a forwarded post whose text is exactly a menu label is intake,
not a press; keys/batches of dialogues that are not armed are untouched,
and the auto (Direct) batch is never cleared. The callback-only unlink
confirm is not a named dialogue and stays armed: its later button press
is itself the confirmation.
"""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import Chat, Message, MessageOriginChannel, Update, User
from telegram.ext import ConversationHandler

from capitalguard.interfaces.telegram import channel_linking_handler as cl
from capitalguard.interfaces.telegram import conversation_handlers as ch
from capitalguard.interfaces.telegram import handler_flow
from capitalguard.interfaces.telegram import historical_forwarding_handler as hf
from capitalguard.interfaces.telegram import log_handler as lh
from capitalguard.interfaces.telegram.keyboards import MAIN_MENU_NAV_TEXTS

NAV = "📂 محفظتي"
KEY = (7, 7)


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


def _registry():
    """Real conversations in handlers.py group-0 registration order."""
    app = MagicMock()
    cl.register_channel_linking_handler(app)
    linking, unlink = (call.args[0] for call in app.add_handler.call_args_list)

    app = MagicMock()
    hf.register_historical_forwarding_handlers(app)
    staging = next(
        call.args[0] for call in app.add_handler.call_args_list
        if isinstance(call.args[0], ConversationHandler)
        and call.args[0].name == "historical_forwarding_intake")

    app = MagicMock()
    ch.register_conversation_handlers(app)
    creation, partial, user_trade = (
        call.args[0] for call in app.add_handler.call_args_list[:3])

    app = MagicMock()
    lh.register_log_handler(app)
    log_conv = app.add_handler.call_args.args[0]

    convs = {
        "channel_linking_conversation": linking,
        "historical_forwarding_intake": staging,
        "recommendation_creation": creation,
        "partial_close_conversation": partial,
        "user_trade_close_conversation": user_trade,
        "direct_trade_log": log_conv,
    }
    handlers = [linking, unlink, staging, creation, partial, user_trade, log_conv]
    return convs, unlink, SimpleNamespace(handlers={0: handlers})


_STATES = {
    "channel_linking_conversation": lambda: cl.AWAITING_CHANNEL_FORWARD,
    "historical_forwarding_intake": lambda: hf.STAGING,
    "recommendation_creation": lambda: ch.AWAITING_PRICES,
    "partial_close_conversation": lambda: ch.AWAIT_PARTIAL_PERCENT,
    "user_trade_close_conversation": lambda: ch.AWAIT_USER_TRADE_CLOSE_PRICE,
    "direct_trade_log": lambda: lh.LOG_AWAIT_INPUT,
}

_NAV_CALLBACKS = {
    "channel_linking_conversation": lambda: cl.nav_exit_linking,
    "historical_forwarding_intake": lambda: hf.nav_exit_staging,
    "recommendation_creation": lambda: ch.nav_exit_creation,
    "partial_close_conversation": lambda: ch.nav_exit_management,
    "user_trade_close_conversation": lambda: ch.nav_exit_management,
    "direct_trade_log": lambda: lh.nav_exit_log,
}


def _armed_user_data():
    return {
        cl.LAST_ACTIVITY_KEY: 123.0,
        hf.BATCH_KEY: 42,
        hf.STAGING_DECLARED_KEY: True,
        hf.AUTO_BATCH_KEY: 43,
        ch.DRAFT_KEY: {"asset": "BTCUSDT"},
        lh.LOG_DRAFT_KEY: {"draft": True},
        ch.PARTIAL_CLOSE_REC_ID_KEY: 5,
        ch.PARTIAL_CLOSE_PERCENT_KEY: 30.0,
        ch.USER_TRADE_CLOSE_ID_KEY: 6,
        ch.ORIGINAL_MESSAGE_CHAT_ID_KEY: 7,
        ch.ORIGINAL_MESSAGE_MESSAGE_ID_KEY: 99,
        ch.AWAITING_INPUT_KEY: {"action": "edit"},
        ch.LAST_INPUT_STATE_KEY: {"action": "edit"},
        ch.PENDING_CHANGE_KEY: {"action": "edit"},
        ch.LAST_ACTIVITY_KEY_MGMT: 123.0,
    }


def _handle(conv, update, ctx):
    checked = conv.check_update(update)
    assert checked is not None
    application = SimpleNamespace(bot=MagicMock(), job_queue=None)
    asyncio.run(conv.handle_update(update, application, checked, ctx))
    return checked


def test_nav_dialogue_names_cover_all_six_dialogues():
    assert set(handler_flow.NAV_DIALOGUE_NAMES) == set(_STATES)


@pytest.mark.parametrize("caller", sorted(_STATES))
def test_one_typed_press_ends_every_armed_dialogue(caller, monkeypatch):
    convs, unlink, application = _registry()
    jobs = {}
    for name, conv in convs.items():
        conv._conversations[KEY] = _STATES[name]()
        jobs[name] = MagicMock()
        conv.timeout_jobs[KEY] = jobs[name]
    unlink._conversations[KEY] = cl.AWAIT_UNLINK_CONFIRM

    dispatch = AsyncMock(return_value=True)
    for module in (cl, hf, ch, lh):
        monkeypatch.setattr(module, "dispatch_main_menu_nav", dispatch)
    ctx = SimpleNamespace(
        application=application, bot=AsyncMock(), user_data=_armed_user_data())

    nav_update = _text_update(NAV)
    checked = _handle(convs[caller], nav_update, ctx)
    assert checked[2].callback is _NAV_CALLBACKS[caller]()

    # No named dialogue stays armed behind the navigation, whichever one
    # took the press; every timeout job is retired exactly once.
    for name, conv in convs.items():
        assert KEY not in conv._conversations, (caller, name)
        jobs[name].schedule_removal.assert_called_once_with()
    # Callback-only unlink confirm is untouched.
    assert unlink._conversations[KEY] == cl.AWAIT_UNLINK_CONFIRM
    # Every armed dialogue's own keys cleaned; the auto (Direct) batch
    # is not the declared staging session and is never cleared.
    assert ctx.user_data == {hf.AUTO_BATCH_KEY: 43}
    assert hf.staging_session_declared(ctx) is False
    dispatch.assert_awaited_once_with(nav_update, ctx)


def test_forwarded_menu_label_is_not_navigation_typed_label_is():
    convs, _unlink, _application = _registry()
    for name, conv in convs.items():
        conv._conversations[KEY] = _STATES[name]()
        for nav_text in MAIN_MENU_NAV_TEXTS:
            # Forwarded label: never the navigation exit. Linking still
            # receives it as the channel forward it was waiting for; the
            # other dialogues do not swallow it as input either.
            checked = conv.check_update(_forward_update(nav_text))
            if name == "channel_linking_conversation":
                assert checked is not None
                assert checked[2].callback is not cl.nav_exit_linking
            else:
                assert checked is None, (name, nav_text)
            # The same label typed (not forwarded) stays navigation.
            checked = conv.check_update(_text_update(nav_text))
            assert checked is not None
            assert checked[2].callback is _NAV_CALLBACKS[name](), (name, nav_text)
        conv._conversations.pop(KEY, None)


def test_unarmed_dialogue_keys_and_batches_are_untouched(monkeypatch):
    # Only linking is armed: its press ends linking alone. Staging,
    # creation, log, and management keys present without a live
    # conversation are left exactly as they were.
    convs, _unlink, application = _registry()
    linking = convs["channel_linking_conversation"]
    linking._conversations[KEY] = cl.AWAITING_CHANNEL_FORWARD
    staging_job = MagicMock()
    convs["historical_forwarding_intake"].timeout_jobs[KEY] = staging_job

    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr(cl, "dispatch_main_menu_nav", dispatch)
    ctx = SimpleNamespace(
        application=application, bot=AsyncMock(), user_data=_armed_user_data())
    nav_update = _text_update(NAV)
    _handle(linking, nav_update, ctx)

    assert KEY not in linking._conversations
    expected = _armed_user_data()
    del expected[cl.LAST_ACTIVITY_KEY]
    assert ctx.user_data == expected
    staging_job.schedule_removal.assert_not_called()
    dispatch.assert_awaited_once_with(nav_update, ctx)


def test_log_press_leaves_unarmed_close_keys_untouched(monkeypatch):
    # The closes are cleaned by another dialogue's press only when they
    # are actually armed; management keys alone do not arm them.
    convs, _unlink, application = _registry()
    log_conv = convs["direct_trade_log"]
    log_conv._conversations[KEY] = lh.LOG_AWAIT_INPUT

    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr(lh, "dispatch_main_menu_nav", dispatch)
    ctx = SimpleNamespace(
        application=application, bot=AsyncMock(), user_data=_armed_user_data())
    nav_update = _text_update(NAV)
    _handle(log_conv, nav_update, ctx)

    assert KEY not in log_conv._conversations
    expected = _armed_user_data()
    del expected[lh.LOG_DRAFT_KEY]
    assert ctx.user_data == expected
    dispatch.assert_awaited_once_with(nav_update, ctx)
