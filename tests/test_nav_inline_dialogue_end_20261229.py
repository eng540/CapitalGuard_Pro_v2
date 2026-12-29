"""Inline navigation ends armed text-input dialogues (live defect
2026-12-29 ~19:47 Aden).

Typed main-menu navigation already ended every armed dialogue, but an
inline navigation press («📜 السجل» = mgmt:show_list:history:1, hub,
back, position card, submenus, pf:help/newrec) opened its screen while
the dialogue stayed armed behind it: a later /cancel still cancelled
the channel link, and a later forward/number could execute the armed
dialogue with no confirmation.

One inline navigation press must leave no named dialogue armed except
recommendation_creation — its unsaved draft, channel selection and
preview survive a display press (reviewer HOLD 2026-12-29 20:01 Aden:
ending it silently wiped user input main never lost) — drop a stray
management text-input prompt armed without a conversation, and end an
armed forward-review correction value while leaving its callback-only
review state (and the callback-only unlink confirm) untouched. Buttons
that belong to a dialogue itself (confirm/cancel edit, pos:cl:trade
which opens the user-trade close dialogue in group 0 of the same
update) and immediate-execution buttons (close_market) end nothing.
"""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import CallbackQuery, Chat, Message, MessageEntity, Update, User
from telegram.ext import ConversationHandler

from capitalguard.domain.entities import UserType
from capitalguard.interfaces.telegram import channel_linking_handler as cl
from capitalguard.interfaces.telegram import commands as cmds
from capitalguard.interfaces.telegram import conversation_handlers as ch
from capitalguard.interfaces.telegram import forward_parsing_handler as fph
from capitalguard.interfaces.telegram import historical_forwarding_handler as hf
from capitalguard.interfaces.telegram import log_handler as lh
from capitalguard.interfaces.telegram import management_handlers as mh

KEY = (7, 7)
USER = User(id=7, is_bot=False, first_name="t")
CHAT = Chat(id=7, type=Chat.PRIVATE)


def _callback_update(data):
    message = Message(
        message_id=10, date=datetime.now(timezone.utc), chat=CHAT,
        from_user=User(id=99, is_bot=True, first_name="bot"), text="screen")
    query = CallbackQuery(
        id="q1", from_user=USER, chat_instance="ci", message=message, data=data)
    return Update(update_id=1, callback_query=query)


def _text_update(text):
    entities = [MessageEntity(
        type=MessageEntity.BOT_COMMAND, offset=0, length=len(text))]
    message = Message(
        message_id=11, date=datetime.now(timezone.utc), chat=CHAT,
        from_user=USER, text=text, entities=entities)
    # CommandHandler reads only bot.username; a real Bot() would pick up
    # this environment's proxy settings and fail before the check.
    message.set_bot(SimpleNamespace(username="cg_test_lab_540_bot"))
    return Update(update_id=2, message=message)


def _registry():
    """Real conversations in handlers.py registration order/groups."""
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

    app = MagicMock()
    fph.register_forward_parsing_handlers(app)
    forward = app.add_handler.call_args_list[0].args[0]
    assert forward.name == "forward_parse_review"

    convs = {
        "channel_linking_conversation": linking,
        "historical_forwarding_intake": staging,
        "recommendation_creation": creation,
        "partial_close_conversation": partial,
        "user_trade_close_conversation": user_trade,
        "direct_trade_log": log_conv,
    }
    application = SimpleNamespace(handlers={
        0: [linking, unlink, staging, creation, partial, user_trade, log_conv],
        1: [forward],
    })
    return convs, unlink, forward, application


_STATES = {
    "channel_linking_conversation": lambda: cl.AWAITING_CHANNEL_FORWARD,
    "historical_forwarding_intake": lambda: hf.STAGING,
    "recommendation_creation": lambda: ch.AWAITING_PRICES,
    "partial_close_conversation": lambda: ch.AWAIT_PARTIAL_PERCENT,
    "user_trade_close_conversation": lambda: ch.AWAIT_USER_TRADE_CLOSE_PRICE,
    "direct_trade_log": lambda: lh.LOG_AWAIT_INPUT,
}


def _armed_user_data():
    return {
        cl.LAST_ACTIVITY_KEY: 123.0,
        hf.BATCH_KEY: 42,
        hf.STAGING_DECLARED_KEY: True,
        hf.AUTO_BATCH_KEY: 43,
        ch.DRAFT_KEY: {"asset": "BTCUSDT", "token": "rev1",
                       "target_channel_ids": [11, 22]},
        ch.CHANNEL_PICKER_KEY: {11, 22},
        ch.LAST_ACTIVITY_KEY_CREATION: 123.0,
        ch.CREATION_MENU_CHAT_ID_KEY: 7,
        ch.CREATION_MENU_MESSAGE_ID_KEY: 55,
        "txtsig_preview": {"asset": "BTCUSDT"},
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


def _ctx(application, user_data):
    return SimpleNamespace(
        application=application, bot=AsyncMock(), user_data=user_data)


def _dispatch(data, ctx, monkeypatch, *, analyst=True):
    """Run the real ActionRouter with only the screen renderers mocked."""
    screens = {}
    for name in ("show_hub", "handle_list_navigation", "show_position",
                 "show_submenu", "handle_edit_confirm",
                 "handle_immediate_action", "confirm_market"):
        screens[name] = AsyncMock()
        monkeypatch.setattr(mh.PortfolioController, name, screens[name])
    db_user = SimpleNamespace(
        id=1, telegram_user_id=7,
        user_type=UserType.ANALYST if analyst else UserType.TRADER)
    asyncio.run(mh.ActionRouter.dispatch(
        _callback_update(data), ctx, MagicMock(), db_user))
    return screens


def test_history_press_ends_armed_channel_linking_and_cancel_cancels_nothing(monkeypatch):
    # The literal live scenario: /link_channel armed, then «📜 السجل».
    convs, _unlink, _forward, application = _registry()
    linking = convs["channel_linking_conversation"]
    linking._conversations[KEY] = cl.AWAITING_CHANNEL_FORWARD
    job = MagicMock()
    linking.timeout_jobs[KEY] = job
    # While armed, /cancel is the linking fallback (it cancelled live).
    assert linking.check_update(_text_update("/cancel")) is not None

    ctx = _ctx(application, {cl.LAST_ACTIVITY_KEY: 123.0, "keep": 1})
    screens = _dispatch("mgmt:show_list:history:1", ctx, monkeypatch)

    screens["handle_list_navigation"].assert_awaited_once()
    assert KEY not in linking._conversations
    job.schedule_removal.assert_called_once_with()
    assert ctx.user_data == {"keep": 1}
    # /cancel after the navigation cancels nothing: no dialogue owns it.
    assert linking.check_update(_text_update("/cancel")) is None


@pytest.mark.parametrize("data,screen", [
    ("mgmt:hub", "show_hub"),
    ("mgmt:show_list:activated:1", "handle_list_navigation"),
    ("mgmt:show_list:history:1", "handle_list_navigation"),
    ("pos:sh:trade:5", "show_position"),
    ("pos:sh:rec:5", "show_position"),
    ("rec:edit_menu:5", "show_submenu"),
    ("rec:close_menu:5", "show_submenu"),
    ("rec:partial_close_menu:5", "show_submenu"),
    ("exit:show_menu:5", "show_submenu"),
])
def test_every_inline_nav_press_ends_five_dialogues_and_spares_creation(data, screen, monkeypatch):
    convs, unlink, _forward, application = _registry()
    jobs = {}
    for name, conv in convs.items():
        conv._conversations[KEY] = _STATES[name]()
        jobs[name] = MagicMock()
        conv.timeout_jobs[KEY] = jobs[name]
    unlink._conversations[KEY] = cl.AWAIT_UNLINK_CONFIRM

    ctx = _ctx(application, _armed_user_data())
    screens = _dispatch(data, ctx, monkeypatch)

    screens[screen].assert_awaited_once()
    for name, conv in convs.items():
        if name == "recommendation_creation":
            # Spared: a display press must not wipe the unsaved draft,
            # channel selection or preview (reviewer HOLD point 2).
            assert conv._conversations[KEY] == ch.AWAITING_PRICES, data
            jobs[name].schedule_removal.assert_not_called()
            continue
        assert KEY not in conv._conversations, (data, name)
        jobs[name].schedule_removal.assert_called_once_with()
    # Callback-only unlink confirm stays: its press is the confirmation.
    assert unlink._conversations[KEY] == cl.AWAIT_UNLINK_CONFIRM
    # Ended dialogues' keys cleaned; creation keys and the auto
    # (Direct) batch (not the declared staging session) survive.
    armed = _armed_user_data()
    assert ctx.user_data == {
        hf.AUTO_BATCH_KEY: 43,
        ch.DRAFT_KEY: armed[ch.DRAFT_KEY],
        ch.CHANNEL_PICKER_KEY: armed[ch.CHANNEL_PICKER_KEY],
        ch.LAST_ACTIVITY_KEY_CREATION: armed[ch.LAST_ACTIVITY_KEY_CREATION],
        ch.CREATION_MENU_CHAT_ID_KEY: armed[ch.CREATION_MENU_CHAT_ID_KEY],
        ch.CREATION_MENU_MESSAGE_ID_KEY: armed[ch.CREATION_MENU_MESSAGE_ID_KEY],
        "txtsig_preview": armed["txtsig_preview"],
    }
    assert hf.staging_session_declared(ctx) is False


def test_display_press_keeps_creation_draft_channels_and_preview(monkeypatch):
    # Reviewer HOLD point 2, literal: creation armed at review with a
    # draft, picked channels and a preview; a display press (history)
    # ends the armed channel link but leaves creation fully resumable.
    convs, _unlink, _forward, application = _registry()
    linking = convs["channel_linking_conversation"]
    linking._conversations[KEY] = cl.AWAITING_CHANNEL_FORWARD
    creation = convs["recommendation_creation"]
    creation._conversations[KEY] = ch.AWAITING_REVIEW
    draft = {"asset": "BTCUSDT", "token": "rev1",
             "target_channel_ids": [11, 22], "preview": {"entry": "1"}}
    user_data = {
        cl.LAST_ACTIVITY_KEY: 123.0,
        ch.DRAFT_KEY: draft,
        ch.CHANNEL_PICKER_KEY: {11, 22},
        ch.LAST_ACTIVITY_KEY_CREATION: 123.0,
        ch.CREATION_MENU_CHAT_ID_KEY: 7,
        ch.CREATION_MENU_MESSAGE_ID_KEY: 55,
        "txtsig_preview": {"asset": "BTCUSDT"},
    }
    ctx = _ctx(application, dict(user_data))
    screens = _dispatch("mgmt:show_list:history:1", ctx, monkeypatch)
    screens["handle_list_navigation"].assert_awaited_once()
    assert KEY not in linking._conversations
    assert creation._conversations[KEY] == ch.AWAITING_REVIEW
    expected = dict(user_data)
    del expected[cl.LAST_ACTIVITY_KEY]
    assert ctx.user_data == expected
    assert ctx.user_data[ch.DRAFT_KEY] is draft


def test_inline_nav_drops_stray_management_input_without_conversation(monkeypatch):
    # An edit button armed a text-input prompt with no conversation:
    # navigation drops it so a later typed value applies to nothing.
    _convs, _unlink, _forward, application = _registry()
    ctx = _ctx(application, {
        ch.AWAITING_INPUT_KEY: {"action": "edit_sl", "rec_id": 5},
        ch.LAST_INPUT_STATE_KEY: {"action": "edit_sl", "rec_id": 5,
                                  "pending": {"kind": "value", "value": "1"}},
        "keep": 1,
    })
    screens = _dispatch("mgmt:show_list:activated:1", ctx, monkeypatch)
    screens["handle_list_navigation"].assert_awaited_once()
    assert ctx.user_data == {"keep": 1}


def test_inline_nav_ends_forward_correction_but_not_review_state(monkeypatch):
    _convs, _unlink, forward, application = _registry()
    forward._conversations[KEY] = fph.AWAIT_CORRECTION_VALUE
    job = MagicMock()
    forward.timeout_jobs[KEY] = job
    ctx = _ctx(application, {
        fph.CURRENT_EDIT_DATA_KEY: {"asset": "BTCUSDT"},
        fph.EDITING_FIELD_KEY: "entry",
        "keep": 1,
    })
    _dispatch("mgmt:hub", ctx, monkeypatch)
    assert KEY not in forward._conversations
    job.schedule_removal.assert_called_once_with()
    assert ctx.user_data == {"keep": 1}

    # The callback-only review state is untouched, as with typed nav.
    _convs, _unlink, forward, application = _registry()
    forward._conversations[KEY] = fph.AWAIT_REVIEW
    ctx = _ctx(application, {fph.CURRENT_EDIT_DATA_KEY: {"asset": "BTCUSDT"}})
    _dispatch("mgmt:hub", ctx, monkeypatch)
    assert forward._conversations[KEY] == fph.AWAIT_REVIEW
    assert ctx.user_data == {fph.CURRENT_EDIT_DATA_KEY: {"asset": "BTCUSDT"}}


@pytest.mark.parametrize("data,screen", [
    ("mgmt:confirm_edit:5:tok", "handle_edit_confirm"),
    ("mgmt:cancel_edit:5:tok", "handle_edit_confirm"),
    ("rec:close_market:5", "handle_immediate_action"),
    ("rec:move_to_be:5", "handle_immediate_action"),
    # Reviewer HOLD point 1: this button opened user_trade_close in
    # group 0 of the same update; the group-1 router must not end the
    # just-opened close-price dialogue (or any other) behind it.
    ("pos:cl:trade:6", "show_position"),
    ("pos:activate_trade:trade:6", "show_position"),
    ("pos:mkt:F:6", "confirm_market"),
])
def test_dialogue_owned_and_execution_buttons_end_nothing(data, screen, monkeypatch):
    convs, _unlink, _forward, application = _registry()
    linking = convs["channel_linking_conversation"]
    linking._conversations[KEY] = cl.AWAITING_CHANNEL_FORWARD
    creation = convs["recommendation_creation"]
    creation._conversations[KEY] = ch.AWAITING_PRICES
    user_trade = convs["user_trade_close_conversation"]
    user_trade._conversations[KEY] = ch.AWAIT_USER_TRADE_CLOSE_PRICE
    ctx = _ctx(application, _armed_user_data())
    screens = _dispatch(data, ctx, monkeypatch)
    screens[screen].assert_awaited_once()
    assert linking._conversations[KEY] == cl.AWAITING_CHANNEL_FORWARD
    assert creation._conversations[KEY] == ch.AWAITING_PRICES
    assert user_trade._conversations[KEY] == ch.AWAIT_USER_TRADE_CLOSE_PRICE
    assert ctx.user_data == _armed_user_data()


@pytest.mark.parametrize("data", ["pf:help", "pf:newrec"])
def test_private_face_nav_ends_armed_dialogue(data):
    convs, _unlink, _forward, application = _registry()
    linking = convs["channel_linking_conversation"]
    linking._conversations[KEY] = cl.AWAITING_CHANNEL_FORWARD
    ctx = _ctx(application, {cl.LAST_ACTIVITY_KEY: 123.0})
    query = SimpleNamespace(
        data=data, from_user=USER, answer=AsyncMock())
    update = SimpleNamespace(
        callback_query=query, effective_chat=CHAT, effective_user=USER)
    asyncio.run(cmds.private_face_callback(update, ctx))
    assert KEY not in linking._conversations
    assert ctx.user_data == {}
    query.answer.assert_awaited_once()
    ctx.bot.send_message.assert_awaited_once()
