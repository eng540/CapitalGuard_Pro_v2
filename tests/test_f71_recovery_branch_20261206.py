"""F-71, review item 3: the recovery branch of review_callback_handler.

Before: when the in-memory session keys were gone, the handler rebuilt the
review data from the stored attempt (dropping any target whose close_percent
was None) and executed the pressed action (e.g. Confirm) on that silently
rebuilt data. After: the handler restores the data (no target drops), re-shows
the review card, returns AWAIT_REVIEW, and does NOT execute the pressed action.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import capitalguard.application.services  # import-cycle guard
from capitalguard.interfaces.telegram import forward_parsing_handler as fh

pytestmark = pytest.mark.asyncio

STORED_RESULT = {
    "asset": "BTCUSDT",
    "side": "LONG",
    "entry": "60000",
    "stop_loss": "59000",
    "targets": [
        {"price": "61000", "close_percent": None},
        {"price": "62000", "close_percent": 100.0},
    ],
}


def _raw_handler():
    func = fh.review_callback_handler
    while hasattr(func, "__wrapped__"):
        func = func.__wrapped__
    return func


def _update():
    message = SimpleNamespace(chat=SimpleNamespace(id=111), message_id=42)
    query = SimpleNamespace(data="cf", message=message, answer=AsyncMock())
    return SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=7))


def _db_session_with_attempt():
    attempt = SimpleNamespace(result_data=dict(STORED_RESULT), raw_content="BTCUSDT LONG ...")
    return SimpleNamespace(get=lambda model, pk: attempt)


async def test_recovery_reshows_card_and_waits_for_explicit_confirmation(monkeypatch):
    monkeypatch.setattr(
        fh.CallbackBuilder, "parse", staticmethod(lambda data: {"action": fh.CallbackAction.CONFIRM.value, "params": []})
    )
    edit = AsyncMock()
    monkeypatch.setattr(fh, "smart_safe_edit", edit)

    def _fail_get_service(*args, **kwargs):  # the pressed Confirm must not reach trade creation
        raise AssertionError("get_service called: the stale action was executed")

    monkeypatch.setattr(fh, "get_service", _fail_get_service)

    context = SimpleNamespace(user_data={fh.PARSING_ATTEMPT_ID_KEY: 5}, bot=SimpleNamespace())
    result = await _raw_handler()(_update(), context, _db_session_with_attempt(), SimpleNamespace(id=7))

    # after: back to the review state, nothing created
    assert result == fh.AWAIT_REVIEW
    edit.assert_awaited_once()
    kwargs = edit.await_args.kwargs
    assert kwargs["reply_markup"] is not None
    assert "Session recovered" in kwargs["text"]

    # restored session data: the None-percent target survived (before: dropped)
    restored = context.user_data[fh.CURRENT_EDIT_DATA_KEY]
    assert len(restored["targets"]) == 2
    assert [t["close_percent"] for t in restored["targets"]] == [None, 100.0]  # unstated stays unstated
    assert context.user_data[fh.ORIGINAL_PARSED_DATA_KEY] == restored
    assert context.user_data[fh.FORWARD_AUDIT_DATA_KEY] == {"channel_info": {"title": "Unknown (Recovered)"}}
    # F-71 follow-up (R5): the recovery branch must restore the attempt's raw
    # content so the re-shown card operates on the recovered text.
    assert context.user_data[fh.RAW_FORWARDED_TEXT_KEY] == "BTCUSDT LONG ..."


async def test_recovery_without_attempt_data_ends_conversation(monkeypatch):
    monkeypatch.setattr(
        fh.CallbackBuilder, "parse", staticmethod(lambda data: {"action": fh.CallbackAction.CONFIRM.value, "params": []})
    )
    edit = AsyncMock()
    monkeypatch.setattr(fh, "smart_safe_edit", edit)
    session = SimpleNamespace(get=lambda model, pk: None)

    context = SimpleNamespace(user_data={fh.PARSING_ATTEMPT_ID_KEY: 5}, bot=SimpleNamespace())
    result = await _raw_handler()(_update(), context, session, SimpleNamespace(id=7))

    from telegram.ext import ConversationHandler
    assert result == ConversationHandler.END
    edit.assert_not_awaited()


def test_recovery_card_shows_literal_share_not_rounded():
    from capitalguard.interfaces.telegram.keyboards import build_editable_review_card
    kb = build_editable_review_card({"asset": "BTCUSDT", "side": "LONG", "entry": 100,
        "stop_loss": 95, "targets": [{"price": "1101.12345678", "close_percent": 99.95},
                                     {"price": "12012.12345678", "close_percent": 0.05},
                                     {"price": 130, "close_percent": None}]})
    card = " ".join(b.text for row in kb.inline_keyboard for b in row)
    assert "1101.12345678@99.95%" in card and "12012.12345678@0.05%" in card
    assert "100.0%" not in card and "130@" not in card and "..." not in card


def test_recovery_card_bounded_with_many_targets():
    from capitalguard.interfaces.telegram.keyboards import build_editable_review_card
    targets = [{"price": 100 + i, "close_percent": None} for i in range(295)]
    targets.append({"price": 999, "close_percent": 100})
    kb = build_editable_review_card({"asset": "BTCUSDT", "side": "LONG", "entry": 100,
        "stop_loss": 95, "targets": targets})
    buttons = [b for row in kb.inline_keyboard for b in row]
    assert len(buttons) <= 20
    texts = [b.text for b in buttons]
    assert any("بقية الأهداف (288)" in t for t in texts)
    assert any("تفعيل" in t for t in texts) and any("Watch" in t for t in texts)


def test_registered_dispatcher_single_answer_expired():
    # Real registration: exactly one conversation handler owns fwd_parse.
    from telegram.ext import Application, ConversationHandler
    app = Application.builder().token("123456:TEST-TOKEN-NOT-REAL").build()
    fh.register_forward_parsing_handlers(app)
    owners = [h for group in app.handlers.values() for h in group
              if isinstance(h, ConversationHandler)]
    assert len(owners) == 1
    assert 2 not in app.handlers


@pytest.mark.asyncio
async def test_dispatcher_expired_callback_single_alert(monkeypatch, db_session):
    from datetime import datetime, timezone
    from telegram import CallbackQuery, Chat, Message, Update, User
    from tests.test_assigned_analyst_text_creation import harness
    tg, actor, *_ = harness(monkeypatch, db_session, "owner")
    async with tg.app:
        msg = Message(9, datetime.now(timezone.utc), tg.chat, from_user=tg.bot_user)
        msg.set_bot(tg.app.bot)
        q = CallbackQuery("1", tg.actor, "fixture", message=msg, data="fwd_parse:cf:activate")
        q.set_bot(tg.app.bot)
        await tg.app.process_update(Update(1, callback_query=q))
    answers = [p for ep, p in tg.sent if ep == "answerCallbackQuery"]
    assert len(answers) == 1 and answers[0].get("show_alert") is True
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("data,alert", [
    ("fwd_parse:edit_field", True),          # malformed edit: one alert
    ("fwd_parse:cf:activate", True),         # expired confirm
    ("save_template:cn:5", False),           # template discard: one ack
])
async def test_dispatcher_callback_single_answer_matrix(monkeypatch, db_session, data, alert):
    from datetime import datetime, timezone
    from telegram import CallbackQuery, Message, Update
    from tests.test_assigned_analyst_text_creation import harness
    tg, actor, *_ = harness(monkeypatch, db_session, "owner")
    async with tg.app:
        msg = Message(9, datetime.now(timezone.utc), tg.chat, from_user=tg.bot_user, text="card")
        msg.set_bot(tg.app.bot)
        q = CallbackQuery("1", tg.actor, "fixture", message=msg, data=data)
        q.set_bot(tg.app.bot)
        await tg.app.process_update(Update(1, callback_query=q))
    answers = [p for ep, p in tg.sent if ep == "answerCallbackQuery"]
    assert len(answers) == 1
    assert bool(answers[0].get("show_alert")) is alert
    if data == "fwd_parse:cf:activate":
        assert "انتهت جلسة المراجعة" in answers[0].get("text", "")
        assert not [1 for ep, _ in tg.sent if ep == "editMessageText"]
    assert not tg.errors
