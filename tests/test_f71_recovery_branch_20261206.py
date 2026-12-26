"""F-71, review item 3: the recovery branch of review_callback_handler.

Before: when the in-memory session keys were gone, the handler rebuilt the
review data from the stored attempt (dropping any target whose close_percent
was None) and executed the pressed action (e.g. Confirm) on that silently
rebuilt data. After: the handler restores the data (no target drops), re-shows
the review card, returns AWAIT_REVIEW, and does NOT execute the pressed action.

The deposited dispatcher section at the bottom drives the same behaviour
through register_all_handlers + Application.process_update (the harness from
tests.test_assigned_analyst_text_creation): expiry with/without an attempt row,
a bare edit_field on a live session, template save/discard/rejected replies,
recovery redraw versus a stale Confirm, the redrawn live buttons, the
296-target output (normal and wide prices), and failure-then-retry paths.
Every callback press must be answered exactly once.
"""
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select
from telegram import CallbackQuery, Message, Update

import capitalguard.application.services  # import-cycle guard
from capitalguard.infrastructure.db.models import ParsingAttempt, ParsingTemplate
from capitalguard.interfaces.telegram import forward_parsing_handler as fh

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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


# ---------------------------------------------------------------------------
# Deposited dispatcher behaviour: register_all_handlers + process_update.
# ---------------------------------------------------------------------------

EXPIRED_TEXT = "انتهت جلسة المراجعة القديمة. أعد توجيه الرسالة الأصلية للبدء من جديد."
SESSION_KEYS = (
    fh.PARSING_ATTEMPT_ID_KEY, fh.ORIGINAL_PARSED_DATA_KEY, fh.CURRENT_EDIT_DATA_KEY,
    fh.EDITING_FIELD_KEY, fh.RAW_FORWARDED_TEXT_KEY, fh.ORIGINAL_MESSAGE_ID_KEY,
    fh.FORWARD_AUDIT_DATA_KEY,
)


def _harness(monkeypatch, db_session):
    from tests.test_assigned_analyst_text_creation import harness
    tg, actor, *_ = harness(monkeypatch, db_session, "owner")
    return tg, actor


async def _press(tg, data, *, message_id=9, text="card"):
    """One raw callback update through the real dispatcher; returns its sends."""
    mark = len(tg.sent)
    tg.next_id += 1
    msg = Message(message_id, tg.now, tg.chat, from_user=tg.bot_user, text=text)
    msg.set_bot(tg.app.bot)
    query = CallbackQuery(str(tg.next_id), tg.actor, "fixture", message=msg, data=data)
    query.set_bot(tg.app.bot)
    await tg.app.process_update(Update(tg.next_id, callback_query=query))
    return tg.sent[mark:]


async def _press_live(tg, callback_data):
    """Press a button exactly as delivered in the last keyboard."""
    mark = len(tg.sent)
    await tg.press(callback_data)
    return tg.sent[mark:]


def _payloads(sent, endpoint):
    return [p for ep, p in sent if ep == endpoint]


def _one_answer(sent, *, alert=None, contains=None):
    answers = _payloads(sent, "answerCallbackQuery")
    assert len(answers) == 1, f"callback answered {len(answers)} times: {answers}"
    if alert is not None:
        assert bool(answers[0].get("show_alert")) is alert
    if contains is not None:
        assert contains in answers[0].get("text", "")
    return answers[0]


def _user_data(tg):
    return tg.app.user_data[tg.chat.id]


def _conversation_states(tg):
    from telegram.ext import ConversationHandler
    return [state for group in tg.app.handlers.values() for handler in group
            if isinstance(handler, ConversationHandler)
            for key, state in handler._conversations.items() if tg.chat.id in key]


def _assert_session_cleaned(tg):
    data = _user_data(tg)
    assert [k for k in SESSION_KEYS if k in data] == []


def _db_writes(db_session):
    """Count INSERT/UPDATE/DELETE statements executed from now on."""
    from sqlalchemy import event
    writes = []
    connection = db_session.connection()
    def record(conn, cursor, statement, parameters, context, executemany):
        verb = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else ""
        # Identity sync (users.first_name) is not a product write of the press.
        if verb in {"INSERT", "UPDATE", "DELETE"} and "UPDATE users SET first_name" not in statement:
            writes.append(statement)
    event.listen(connection, "before_cursor_execute", record)
    return writes, lambda: event.remove(connection, "before_cursor_execute", record)


def _seed_attempt(db_session, actor, *, result_data=STORED_RESULT, raw_content="BTCUSDT LONG ...",
                  was_corrected=False, corrections_diff=None, user_id=None):
    attempt = ParsingAttempt(
        user_id=user_id if user_id is not None else actor.id,
        raw_content=raw_content, result_data=result_data,
        was_successful=True, was_corrected=was_corrected,
        corrections_diff=corrections_diff,
    )
    db_session.add(attempt)
    db_session.flush()
    return attempt


def _stage_active(tg, *, attempt_id=None, message_id=9, targets=None):
    data = {
        "asset": "BTCUSDT", "side": "LONG", "entry": Decimal("100"),
        "stop_loss": Decimal("95"),
        "targets": targets if targets is not None else [
            {"price": Decimal("110"), "close_percent": None},
            {"price": Decimal("120"), "close_percent": 100.0},
        ],
    }
    _user_data(tg).update({
        fh.CURRENT_EDIT_DATA_KEY: data,
        fh.ORIGINAL_PARSED_DATA_KEY: dict(data),
        fh.ORIGINAL_MESSAGE_ID_KEY: message_id,
        fh.FORWARD_AUDIT_DATA_KEY: {"channel_info": {"title": "Fixture Channel"}},
        fh.RAW_FORWARDED_TEXT_KEY: "BTCUSDT LONG ...",
    })
    if attempt_id is not None:
        _user_data(tg)[fh.PARSING_ATTEMPT_ID_KEY] = attempt_id
    return data


def _fake_trade(monkeypatch, *, validate_side_effect=None, create_side_effect=None,
                create_result=None):
    fake = SimpleNamespace(
        _validate_recommendation_data=Mock(side_effect=validate_side_effect),
        create_trade_from_forwarding_async=AsyncMock(
            side_effect=create_side_effect,
            return_value=create_result or {"success": True, "trade_id": 77, "asset": "BTCUSDT"},
        ),
        create_watch_from_review_async=AsyncMock(
            return_value={"success": True, "trade_id": 78, "asset": "BTCUSDT"}),
    )
    monkeypatch.setattr(fh, "get_service", lambda _ctx, _name, _type: fake)
    return fake


def _buttons(sent):
    markup = next(p["reply_markup"] for ep, p in reversed(sent)
                  if ep == "editMessageText" and p.get("reply_markup") is not None)
    return [b for row in markup.inline_keyboard for b in row]


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [
    "fwd_parse:cf:activate", "fwd_parse:cn:discard", "fwd_parse:edit_field:entry",
])
async def test_dispatcher_expired_without_attempt_single_alert_no_action(
        monkeypatch, db_session, data):
    """Expiry with no attempt staged: one alert, no edit, nothing executed,
    and a repeat press is answered the same way (conversation has ended)."""
    tg, _actor = _harness(monkeypatch, db_session)
    fake = _fake_trade(monkeypatch)
    writes, stop = _db_writes(db_session)
    async with tg.app:
        for _ in range(2):  # repeat press: conversation already ENDed
            sent = await _press(tg, data)
            answer = _one_answer(sent, alert=True)
            assert answer.get("text") == EXPIRED_TEXT
            assert not _payloads(sent, "editMessageText")
            assert not _payloads(sent, "sendMessage")
            assert _conversation_states(tg) == []
    fake.create_trade_from_forwarding_async.assert_not_awaited()
    fake.create_watch_from_review_async.assert_not_awaited()
    stop()
    assert writes == [], writes
    _assert_session_cleaned(tg)
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["missing-row", "empty-result", "none-result"])
async def test_dispatcher_attempt_without_usable_row_expires(
        monkeypatch, db_session, case):
    """An attempt id whose row is gone (or carries no result) cannot recover:
    one expired alert, no redraw, staged state cleaned."""
    tg, actor = _harness(monkeypatch, db_session)
    fake = _fake_trade(monkeypatch)
    if case == "missing-row":
        attempt_id = 999999
    else:
        attempt_id = _seed_attempt(
            db_session, actor, result_data={} if case == "empty-result" else None).id
    _user_data(tg)[fh.PARSING_ATTEMPT_ID_KEY] = attempt_id
    writes, stop = _db_writes(db_session)
    async with tg.app:
        sent = await _press(tg, "fwd_parse:cf:activate")
        assert _conversation_states(tg) == []
        sent_repeat = await _press(tg, "fwd_parse:cf:activate")
        assert _conversation_states(tg) == []
    stop()
    assert writes == [], writes
    for press_sent in (sent, sent_repeat):
        answer = _one_answer(press_sent, alert=True)
        assert answer.get("text") == EXPIRED_TEXT
        assert not _payloads(press_sent, "editMessageText")
        assert not _payloads(press_sent, "sendMessage")
    assert not _payloads(sent, "editMessageText")
    assert not _payloads(sent, "sendMessage")
    fake.create_trade_from_forwarding_async.assert_not_awaited()
    _assert_session_cleaned(tg)
    assert not tg.errors


@pytest.mark.asyncio
async def test_dispatcher_bare_edit_field_on_live_session_then_correction_retry(
        monkeypatch, db_session):
    """A bare edit_field (no field param) on a live session is one invalid-
    button alert and arms nothing; the session stays live, a real field edit
    prompts, a bad value is rejected in place, a good value redraws the card,
    and the redrawn Cancel button ends the session."""
    tg, _actor = _harness(monkeypatch, db_session)
    _fake_trade(monkeypatch)
    data = _stage_active(tg)
    writes, stop = _db_writes(db_session)
    async with tg.app:
        sent = await _press(tg, "fwd_parse:edit_field")
        answer = _one_answer(sent, alert=True)
        assert answer.get("text") == "زر تحرير غير صالح؛ افتح البطاقة من جديد."
        stop()
        assert writes == [], writes
        assert not _payloads(sent, "editMessageText")
        assert fh.EDITING_FIELD_KEY not in _user_data(tg)
        assert _user_data(tg)[fh.CURRENT_EDIT_DATA_KEY] is data

        sent = await _press(tg, "fwd_parse:edit_field:entry")
        _one_answer(sent, alert=False)
        assert "Editing Field: Entry" in _payloads(sent, "editMessageText")[0]["text"]
        assert _user_data(tg)[fh.EDITING_FIELD_KEY] == "entry"

        mark = len(tg.sent)
        await tg.text("not-a-price")
        edits = _payloads(tg.sent[mark:], "editMessageText")
        assert any("Invalid Input" in p["text"] for p in edits)
        assert _user_data(tg)[fh.EDITING_FIELD_KEY] == "entry"  # still correcting
        assert data["entry"] == Decimal("100")

        mark = len(tg.sent)
        await tg.text("101.5")
        edits = _payloads(tg.sent[mark:], "editMessageText")
        assert any("Value updated" in p["text"] for p in edits)
        assert fh.EDITING_FIELD_KEY not in _user_data(tg)
        assert data["entry"] == Decimal("101.5")
        assert any("Entry: 101.5" in b.text for b in _buttons(tg.sent[mark:]))

        sent = await _press_live(tg, "fwd_parse:cn:discard")
        _one_answer(sent, alert=False)
        assert "Operation cancelled" in _payloads(sent, "editMessageText")[0]["text"]
    _assert_session_cleaned(tg)
    assert not tg.errors


@pytest.mark.asyncio
async def test_dispatcher_template_save_discard_and_rejected_replies(
        monkeypatch, db_session):
    """Template buttons: save stores one template for a corrected own attempt,
    discard stores nothing, and a save the handler must reject (uncorrected,
    another user's, or a malformed id) replies without storing. Every press
    is answered exactly once and its keyboard is removed."""
    from capitalguard.infrastructure.db.repository import UserRepository
    tg, actor = _harness(monkeypatch, db_session)
    other = UserRepository(db_session).find_or_create(840199, is_active=True)
    corrected = _seed_attempt(db_session, actor, was_corrected=True,
                              corrections_diff={"entry": {"old": "99", "new": "100"}},
                              raw_content="RAW-TEMPLATE-MARKER")
    uncorrected = _seed_attempt(db_session, actor, was_corrected=False)
    foreign = _seed_attempt(db_session, actor, was_corrected=True, user_id=other.id)

    def templates():
        return db_session.scalars(select(ParsingTemplate)).all()

    async with tg.app:
        sent = await _press(tg, f"save_template:cf:{corrected.id}", text="Save this format?")
        _one_answer(sent, alert=False)
        assert [ep for ep, _ in sent] == ["answerCallbackQuery", "editMessageText", "sendMessage"]
        edit = _payloads(sent, "editMessageText")[0]
        assert edit["text"] == "Save this format?" and edit.get("reply_markup") is None
        reply = _payloads(sent, "sendMessage")[0]["text"]
        assert "Template suggestion (ID:" in reply and "submitted for review" in reply
        stored = templates()
        assert len(stored) == 1
        assert stored[0].analyst_id == actor.id
        assert stored[0].stats == {"source_attempt_id": corrected.id}
        assert "RAW-TEMPLATE-MARKER" in stored[0].pattern_value

        sent = await _press(tg, f"save_template:cn:{corrected.id}", text="Save this format?")
        _one_answer(sent, alert=False)
        assert [ep for ep, _ in sent] == ["answerCallbackQuery", "editMessageText", "sendMessage"]
        assert _payloads(sent, "editMessageText")[0].get("reply_markup") is None
        assert "Template suggestion discarded" in _payloads(sent, "sendMessage")[0]["text"]
        assert len(templates()) == 1

        for rejected in (f"save_template:cf:{uncorrected.id}",
                         f"save_template:cf:{foreign.id}",
                         "save_template:cf:999999"):
            sent = await _press(tg, rejected, text="Save this format?")
            _one_answer(sent, alert=False)
            assert [ep for ep, _ in sent] == ["answerCallbackQuery", "editMessageText", "sendMessage"]
            assert "Error submitting template suggestion" in \
                _payloads(sent, "sendMessage")[0]["text"]
            assert len(templates()) == 1

        sent = await _press(tg, "save_template:cf:not-a-number", text="Save this format?")
        _one_answer(sent, alert=False)
        assert [ep for ep, _ in sent] == ["answerCallbackQuery", "editMessageText", "sendMessage"]
        assert "Template suggestion discarded" in _payloads(sent, "sendMessage")[0]["text"]
        assert len(templates()) == 1
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cf", "cn"])
async def test_dispatcher_template_reply_failure_still_answered_once_then_retry(
        monkeypatch, db_session, action):
    """The template callback is answered before the reply is sent, so a
    rejected reply never leaves the press unanswered or double-answered;
    pressing again after the failure completes normally."""
    tg, actor = _harness(monkeypatch, db_session)
    attempt = _seed_attempt(db_session, actor, was_corrected=True)
    fail = {"send": True}
    original_post = tg.post

    attempts = []

    async def flaky_post(endpoint, data=None):
        attempts.append(endpoint)
        if fail["send"] and endpoint == "sendMessage":
            raise RuntimeError("reply rejected by fixture")
        return await original_post(endpoint, data)

    monkeypatch.setattr(tg, "post", flaky_post)
    # Commit the fixture savepoint so the handler-error rollback below undoes
    # only this press, as it would against long-committed production rows.
    db_session.commit()
    async with tg.app:
        sent = await _press(tg, f"save_template:{action}:{attempt.id}", text="Save this format?")
        _one_answer(sent, alert=False)
        assert [ep for ep, _ in sent] == ["answerCallbackQuery", "editMessageText"]
        assert [a for a in attempts if a != "getMe"][:3] == ["answerCallbackQuery", "editMessageText", "sendMessage"]
        assert _payloads(sent, "editMessageText")[0].get("reply_markup") is None
        assert len(tg.errors) == 1  # the rejected reply, nothing else

        fail["send"] = False
        tg.errors.clear()
        sent = await _press(tg, f"save_template:{action}:{attempt.id}", text="Save this format?")
        _one_answer(sent, alert=False)
        assert [ep for ep, _ in sent] == ["answerCallbackQuery", "editMessageText", "sendMessage"]
        expected = "submitted for review" if action == "cf" else "Template suggestion discarded"
        assert expected in _payloads(sent, "sendMessage")[0]["text"]
    assert not tg.errors


@pytest.mark.asyncio
async def test_dispatcher_recovery_redraw_stale_confirm_then_live_confirm(
        monkeypatch, db_session):
    """A stale Confirm on a lost session only redraws the recovered card
    (unstated share kept, raw text restored, nothing created); the redrawn
    Confirm button then executes exactly once on the restored data."""
    tg, actor = _harness(monkeypatch, db_session)
    fake = _fake_trade(monkeypatch)
    attempt = _seed_attempt(db_session, actor)
    _user_data(tg)[fh.PARSING_ATTEMPT_ID_KEY] = attempt.id
    async with tg.app:
        sent = await _press(tg, "fwd_parse:cf:activate")
        _one_answer(sent, alert=False)
        edits = _payloads(sent, "editMessageText")
        assert len(edits) == 1 and "Session recovered" in edits[0]["text"]
        callbacks = {b.callback_data for b in _buttons(sent)}
        assert {"fwd_parse:cf:activate", "fwd_parse:watch:watch",
                "fwd_parse:cn:discard", "fwd_parse:edit_field:targets"} <= callbacks
        fake.create_trade_from_forwarding_async.assert_not_awaited()

        restored = _user_data(tg)[fh.CURRENT_EDIT_DATA_KEY]
        assert [t["price"] for t in restored["targets"]] == [Decimal("61000"), Decimal("62000")]
        assert [t["close_percent"] for t in restored["targets"]] == [None, 100.0]
        assert _user_data(tg)[fh.RAW_FORWARDED_TEXT_KEY] == "BTCUSDT LONG ..."
        assert _user_data(tg)[fh.ORIGINAL_MESSAGE_ID_KEY] == 9
        assert _user_data(tg)[fh.FORWARD_AUDIT_DATA_KEY] == \
            {"channel_info": {"title": "Unknown (Recovered)"}}

        sent = await _press_live(tg, "fwd_parse:cf:activate")
        _one_answer(sent, alert=False)
        fake.create_trade_from_forwarding_async.assert_awaited_once()
        kwargs = fake.create_trade_from_forwarding_async.await_args.kwargs
        assert kwargs["trade_data"] is restored
        assert kwargs["status_to_set"] == "PENDING_ACTIVATION"
        assert kwargs["original_text"] == "BTCUSDT LONG ..."
        assert any("Trade #77" in p["text"] for p in _payloads(sent, "editMessageText"))
        assert not _payloads(sent, "sendMessage")  # uncorrected: no template prompt
    _assert_session_cleaned(tg)
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [
    "fwd_parse:watch:watch", "fwd_parse:edit_field:targets", "fwd_parse:cn:discard",
])
async def test_dispatcher_recovery_stale_buttons_only_redraw(
        monkeypatch, db_session, stale):
    """Any stale button (Watch / edit / Cancel) on a lost session redraws the
    recovered card and executes nothing; the redrawn Cancel then works."""
    tg, actor = _harness(monkeypatch, db_session)
    fake = _fake_trade(monkeypatch)
    attempt = _seed_attempt(db_session, actor)
    _user_data(tg)[fh.PARSING_ATTEMPT_ID_KEY] = attempt.id
    async with tg.app:
        sent = await _press(tg, stale)
        _one_answer(sent, alert=False)
        assert "Session recovered" in _payloads(sent, "editMessageText")[0]["text"]
        assert fh.EDITING_FIELD_KEY not in _user_data(tg)
        fake.create_trade_from_forwarding_async.assert_not_awaited()
        fake.create_watch_from_review_async.assert_not_awaited()

        sent = await _press_live(tg, "fwd_parse:cn:discard")
        _one_answer(sent, alert=False)
        assert "Operation cancelled" in _payloads(sent, "editMessageText")[0]["text"]
    _assert_session_cleaned(tg)
    assert not tg.errors


@pytest.mark.asyncio
async def test_dispatcher_live_watch_button_after_recovery(monkeypatch, db_session):
    """The redrawn Watch button creates a watch item (not a trade) once."""
    tg, actor = _harness(monkeypatch, db_session)
    fake = _fake_trade(monkeypatch)
    attempt = _seed_attempt(db_session, actor)
    _user_data(tg)[fh.PARSING_ATTEMPT_ID_KEY] = attempt.id
    async with tg.app:
        await _press(tg, "fwd_parse:cf:activate")  # stale: redraw only
        sent = await _press_live(tg, "fwd_parse:watch:watch")
        _one_answer(sent, alert=False)
        fake.create_watch_from_review_async.assert_awaited_once()
        fake.create_trade_from_forwarding_async.assert_not_awaited()
        assert any("Added to Watchlist" in p["text"]
                   for p in _payloads(sent, "editMessageText"))
    _assert_session_cleaned(tg)
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("wide", [False, True], ids=["normal", "wide"])
async def test_dispatcher_296_targets_output_bounded_card_complete_list(
        monkeypatch, db_session, wide):
    """296 targets: the recovered card stays bounded (first 8 + remainder
    button, controls kept) and the live targets button outputs every target
    whole, paginated within Telegram limits — normal and wide prices alike."""
    tg, actor = _harness(monkeypatch, db_session)
    _fake_trade(monkeypatch)
    if wide:
        targets = [{"price": f"{123456789 + i}.12345678", "close_percent": 0.05}
                   for i in range(1, 297)]
        def line(i):
            return f"TP{i}: {123456789 + i}.12345678@0.05%"
    else:
        targets = [{"price": str(100 + i),
                    "close_percent": 100 if i == 296 else None}
                   for i in range(1, 297)]
        def line(i):
            return f"TP{i}: {100 + i}" + ("@100.0%" if i == 296 else "")
    attempt = _seed_attempt(db_session, actor, result_data={
        "asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "95",
        "targets": targets,
    })
    _user_data(tg)[fh.PARSING_ATTEMPT_ID_KEY] = attempt.id
    async with tg.app:
        sent = await _press(tg, "fwd_parse:edit_field:targets")  # stale: redraw
        _one_answer(sent, alert=False)
        buttons = _buttons(sent)
        assert len(buttons) <= 17
        texts = [b.text for b in buttons]
        assert any("بقية الأهداف (288)" in t for t in texts)
        assert any("TP8:" in t for t in texts)
        assert not any("TP9:" in t for t in texts)
        assert any("تفعيل" in t for t in texts) and any("Watch" in t for t in texts)
        assert fh.EDITING_FIELD_KEY not in _user_data(tg)

        sent = await _press_live(tg, "fwd_parse:edit_field:targets")
        _one_answer(sent, alert=False)
        chunks = [p["text"] for p in _payloads(sent, "sendMessage")]
        assert chunks and all(len(c) <= 3500 for c in chunks)
        assert [len(c) for c in chunks] == ([3498, 3487, 2399] if wide else [3177])
        assert len(buttons) == 17
        if wide:
            anchors = [("TP1:", "TP112:"), ("TP113:", "TP221:"), ("TP222:", "TP296:")]
            for chunk, (first, last) in zip(chunks, anchors):
                lines = [ln for ln in chunk.splitlines() if ln.startswith("TP")]
                assert lines[0].startswith(first) and lines[-1].startswith(last)
        listed = [ln for c in chunks for ln in c.splitlines() if ln.startswith("TP")]
        assert listed == [line(i) for i in range(1, 297)]
        assert "..." not in "\n".join(chunks)
        assert any("Editing Field: Targets" in p["text"]
                   for p in _payloads(sent, "editMessageText"))
        assert _user_data(tg)[fh.EDITING_FIELD_KEY] == "targets"

        sent = await _press_live(tg, "fwd_parse:cn:edit")
        _one_answer(sent, alert=False)
        assert "Operation cancelled" in _payloads(sent, "editMessageText")[0]["text"]
    _assert_session_cleaned(tg)
    assert not tg.errors


@pytest.mark.asyncio
async def test_dispatcher_recovery_redraw_failure_then_retry(monkeypatch, db_session):
    """If the recovery redraw cannot be delivered, the press gets one retry
    alert, nothing is staged and nothing executes; pressing again redraws."""
    tg, actor = _harness(monkeypatch, db_session)
    fake = _fake_trade(monkeypatch)
    attempt = _seed_attempt(db_session, actor)
    _user_data(tg)[fh.PARSING_ATTEMPT_ID_KEY] = attempt.id
    fail = {"edit": True}
    original_edit = fh.smart_safe_edit

    async def flaky_edit(*args, **kwargs):
        return False if fail["edit"] else await original_edit(*args, **kwargs)

    monkeypatch.setattr(fh, "smart_safe_edit", flaky_edit)
    async with tg.app:
        sent = await _press(tg, "fwd_parse:cf:activate")
        _one_answer(sent, alert=True, contains="تعذّر عرض المراجعة المستعادة")
        assert not _payloads(sent, "editMessageText")
        assert fh.CURRENT_EDIT_DATA_KEY not in _user_data(tg)
        assert _user_data(tg)[fh.PARSING_ATTEMPT_ID_KEY] == attempt.id  # retryable
        fake.create_trade_from_forwarding_async.assert_not_awaited()

        fail["edit"] = False
        sent = await _press(tg, "fwd_parse:cf:activate")
        _one_answer(sent, alert=False)
        assert "Session recovered" in _payloads(sent, "editMessageText")[0]["text"]
        assert fh.CURRENT_EDIT_DATA_KEY in _user_data(tg)
        fake.create_trade_from_forwarding_async.assert_not_awaited()
    assert not tg.errors


@pytest.mark.asyncio
async def test_dispatcher_edit_prompt_failure_then_retry(monkeypatch, db_session):
    """A failed edit-prompt delivery arms no field and answers one retry
    alert; the same button then prompts normally."""
    tg, _actor = _harness(monkeypatch, db_session)
    _fake_trade(monkeypatch)
    _stage_active(tg)
    fail = {"edit": True}
    original_edit = fh.smart_safe_edit

    async def flaky_edit(*args, **kwargs):
        return False if fail["edit"] else await original_edit(*args, **kwargs)

    monkeypatch.setattr(fh, "smart_safe_edit", flaky_edit)
    async with tg.app:
        sent = await _press(tg, "fwd_parse:edit_field:entry")
        _one_answer(sent, alert=True, contains="تعذّر عرض موجه التحرير")
        assert fh.EDITING_FIELD_KEY not in _user_data(tg)

        fail["edit"] = False
        sent = await _press(tg, "fwd_parse:edit_field:entry")
        _one_answer(sent, alert=False)
        assert "Editing Field: Entry" in _payloads(sent, "editMessageText")[0]["text"]
        assert _user_data(tg)[fh.EDITING_FIELD_KEY] == "entry"
    assert not tg.errors


@pytest.mark.asyncio
async def test_dispatcher_targets_list_send_failure_then_retry(monkeypatch, db_session):
    """If sending the complete current-targets list fails, no edit is armed
    and one retry alert is answered; pressing again lists and prompts."""
    tg, _actor = _harness(monkeypatch, db_session)
    _fake_trade(monkeypatch)
    _stage_active(tg)
    fail = {"send": True}
    original_post = tg.post

    async def flaky_post(endpoint, data=None):
        if fail["send"] and endpoint == "sendMessage":
            raise RuntimeError("send rejected by fixture")
        return await original_post(endpoint, data)

    monkeypatch.setattr(tg, "post", flaky_post)
    async with tg.app:
        sent = await _press(tg, "fwd_parse:edit_field:targets")
        _one_answer(sent, alert=True, contains="تعذّر إرسال الأهداف كاملة")
        assert not _payloads(sent, "editMessageText")
        assert fh.EDITING_FIELD_KEY not in _user_data(tg)

        fail["send"] = False
        sent = await _press(tg, "fwd_parse:edit_field:targets")
        _one_answer(sent, alert=False)
        listed = "\n".join(p["text"] for p in _payloads(sent, "sendMessage"))
        assert "TP1: 110" in listed and "TP2: 120@100.0%" in listed
        assert any("Editing Field: Targets" in p["text"]
                   for p in _payloads(sent, "editMessageText"))
        assert _user_data(tg)[fh.EDITING_FIELD_KEY] == "targets"
    assert not tg.errors


@pytest.mark.asyncio
async def test_dispatcher_confirm_validation_failure_stays_live_then_retry(
        monkeypatch, db_session):
    """A validation refusal on Confirm shows the named defect, creates
    nothing and keeps the review live; confirming again succeeds."""
    tg, _actor = _harness(monkeypatch, db_session)
    fake = _fake_trade(monkeypatch, validate_side_effect=[
        ValueError("LONG SL must be < Entry."), None])
    _stage_active(tg)
    async with tg.app:
        sent = await _press(tg, "fwd_parse:cf:activate")
        _one_answer(sent, alert=False)
        assert any("ضع وقف LONG تحت سعر الدخول." in p["text"]  # Arabic face, HTML card
                   for p in _payloads(sent, "editMessageText"))
        fake.create_trade_from_forwarding_async.assert_not_awaited()
        assert fh.CURRENT_EDIT_DATA_KEY in _user_data(tg)

        sent = await _press(tg, "fwd_parse:cf:activate")
        _one_answer(sent, alert=False)
        fake.create_trade_from_forwarding_async.assert_awaited_once()
        assert any("Trade #77" in p["text"] for p in _payloads(sent, "editMessageText"))
    _assert_session_cleaned(tg)
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["raise", "rejected"])
async def test_dispatcher_confirm_creation_failure_cleans_then_expired(
        monkeypatch, db_session, mode):
    """A creation failure (exception or refused result) is reported once, the
    session is cleaned, and a later Confirm is an expired press that does
    not re-execute creation."""
    tg, _actor = _harness(monkeypatch, db_session)
    if mode == "raise":
        fake = _fake_trade(monkeypatch, create_side_effect=RuntimeError("fixture down"))
        expected = "Error saving trade. Please try again later."
    else:
        fake = _fake_trade(monkeypatch,
                           create_result={"success": False, "error": "fixture refusal"})
        expected = "fixture refusal"
    _stage_active(tg)
    async with tg.app:
        sent = await _press(tg, "fwd_parse:cf:activate")
        _one_answer(sent, alert=False)
        assert any(expected in p["text"] for p in _payloads(sent, "editMessageText"))
        fake.create_trade_from_forwarding_async.assert_awaited_once()
        _assert_session_cleaned(tg)

        sent = await _press(tg, "fwd_parse:cf:activate")
        _one_answer(sent, alert=True, contains=EXPIRED_TEXT)
        assert fake.create_trade_from_forwarding_async.await_count == 1
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_id", [19, None], ids=["stored-19", "fallback-19"])
@pytest.mark.parametrize("redraw_ok", [True, False], ids=["redraw-ok", "redraw-rejected"])
async def test_dispatcher_redraw_unpublished_keys_then_explicit_confirm_once(
        monkeypatch, db_session, stored_id, redraw_ok):
    """Recovery redraw (stored message id or fallback #19): staged keys are
    unpublished during the edit and stay unpublished on rejection, publish
    only after success; the stale press writes/creates nothing and the next
    explicit Confirm creates exactly once."""
    tg, actor = _harness(monkeypatch, db_session)
    fake = _fake_trade(monkeypatch)
    attempt = _seed_attempt(db_session, actor)
    _user_data(tg)[fh.PARSING_ATTEMPT_ID_KEY] = attempt.id
    if stored_id is not None:
        _user_data(tg)[fh.ORIGINAL_MESSAGE_ID_KEY] = stored_id
    seen_during_edit = []
    fail = {"edit": not redraw_ok}
    original_edit = fh.smart_safe_edit

    async def probing_edit(*args, **kwargs):
        seen_during_edit.append(set(_user_data(tg)))
        return False if fail["edit"] else await original_edit(*args, **kwargs)

    monkeypatch.setattr(fh, "smart_safe_edit", probing_edit)
    writes, stop = _db_writes(db_session)
    async with tg.app:
        sent = await _press(tg, "fwd_parse:cf:activate", message_id=19)
        assert seen_during_edit
        for keys in seen_during_edit:
            for key in (fh.CURRENT_EDIT_DATA_KEY, fh.ORIGINAL_PARSED_DATA_KEY,
                        fh.FORWARD_AUDIT_DATA_KEY, fh.RAW_FORWARDED_TEXT_KEY):
                assert key not in keys, key
            if stored_id is None:
                assert fh.ORIGINAL_MESSAGE_ID_KEY not in keys
        fake.create_trade_from_forwarding_async.assert_not_awaited()
        if not redraw_ok:
            _one_answer(sent, alert=True, contains="تعذّر عرض المراجعة المستعادة")
            for key in (fh.CURRENT_EDIT_DATA_KEY, fh.ORIGINAL_PARSED_DATA_KEY,
                        fh.FORWARD_AUDIT_DATA_KEY, fh.RAW_FORWARDED_TEXT_KEY):
                assert key not in _user_data(tg), key
            if stored_id is None:
                assert fh.ORIGINAL_MESSAGE_ID_KEY not in _user_data(tg)
            fail["edit"] = False
            sent = await _press(tg, "fwd_parse:cf:activate", message_id=19)
        _one_answer(sent, alert=False)
        assert _user_data(tg)[fh.ORIGINAL_MESSAGE_ID_KEY] == 19
        for key in (fh.CURRENT_EDIT_DATA_KEY, fh.ORIGINAL_PARSED_DATA_KEY,
                    fh.FORWARD_AUDIT_DATA_KEY, fh.RAW_FORWARDED_TEXT_KEY):
            assert key in _user_data(tg), key
        stop()
        assert writes == [], writes  # stale press + redraw wrote nothing
        fake.create_trade_from_forwarding_async.assert_not_awaited()

        sent = await _press_live(tg, "fwd_parse:cf:activate")
        _one_answer(sent, alert=False)
        fake.create_trade_from_forwarding_async.assert_awaited_once()
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["live", "recovered"])
@pytest.mark.parametrize("button", ["confirm", "watch", "cancel", "targets", "leverage"])
async def test_dispatcher_five_buttons_live_and_recovered_write_counts(
        monkeypatch, db_session, origin, button):
    """The five control buttons, live and after recovery: one answer each,
    creation/watch writes exactly once where the button means it, edit
    buttons arm only their field, payloads within Telegram's 1-64 bytes."""
    tg, actor = _harness(monkeypatch, db_session)
    fake = _fake_trade(monkeypatch)
    if origin == "live":
        _stage_active(tg)
    else:
        attempt = _seed_attempt(db_session, actor)
        _user_data(tg)[fh.PARSING_ATTEMPT_ID_KEY] = attempt.id
    data = {
        "confirm": "fwd_parse:cf:activate",
        "watch": "fwd_parse:watch:watch",
        "cancel": "fwd_parse:cn:discard",
        "targets": "fwd_parse:edit_field:targets",
        "leverage": "fwd_parse:edit_field:leverage",
    }[button]
    assert 1 <= len(data.encode()) <= 64
    async with tg.app:
        if origin == "recovered":
            sent = await _press(tg, "fwd_parse:cf:activate")  # stale: redraw
            _one_answer(sent, alert=False)
            buttons = _buttons(sent)
            assert all(1 <= len(b.callback_data.encode()) <= 64 for b in buttons)
            fake.create_trade_from_forwarding_async.assert_not_awaited()
            sent = await _press_live(tg, data)
        else:
            sent = await _press(tg, data)
        _one_answer(sent, alert=False)
        if button == "confirm":
            fake.create_trade_from_forwarding_async.assert_awaited_once()
            fake.create_watch_from_review_async.assert_not_awaited()
            _assert_session_cleaned(tg)
        elif button == "watch":
            fake.create_watch_from_review_async.assert_awaited_once()
            fake.create_trade_from_forwarding_async.assert_not_awaited()
            _assert_session_cleaned(tg)
        elif button == "cancel":
            fake.create_trade_from_forwarding_async.assert_not_awaited()
            fake.create_watch_from_review_async.assert_not_awaited()
            _assert_session_cleaned(tg)
        else:
            fake.create_trade_from_forwarding_async.assert_not_awaited()
            fake.create_watch_from_review_async.assert_not_awaited()
            assert _user_data(tg)[fh.EDITING_FIELD_KEY] == button
            prompt = _payloads(sent, "editMessageText")[-1]["text"]
            assert f"Editing Field: {button.title()}" in prompt
            if button == "leverage":
                assert "integer 1-125" in prompt
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("wide", [False, True], ids=["normal-live", "wide-live"])
async def test_dispatcher_296_targets_live_exact_shape_and_anchors(
        monkeypatch, db_session, wide):
    """Live (not recovered) 296 targets: exact chunk shape and anchors."""
    tg, _actor = _harness(monkeypatch, db_session)
    _fake_trade(monkeypatch)
    if wide:
        targets = [{"price": Decimal(f"{123456789 + i}.12345678"),
                    "close_percent": 0.05} for i in range(1, 297)]
        expected_lengths = [3498, 3487, 2399]
        anchors = [("TP1:", "TP112:"), ("TP113:", "TP221:"), ("TP222:", "TP296:")]
    else:
        targets = [{"price": Decimal(100 + i),
                    "close_percent": 100 if i == 296 else None}
                   for i in range(1, 297)]
        expected_lengths = [3175]  # live share is int 100, recovered is 100.0
        anchors = [("TP1:", "TP296:")]
    _stage_active(tg, targets=targets)
    async with tg.app:
        sent = await _press(tg, "fwd_parse:edit_field:targets")
        _one_answer(sent, alert=False)
        chunks = [p["text"] for p in _payloads(sent, "sendMessage")]
        assert [len(c) for c in chunks] == expected_lengths
        for chunk, (first, last) in zip(chunks, anchors):
            lines = [ln for ln in chunk.splitlines() if ln.startswith("TP")]
            assert lines[0].startswith(first) and lines[-1].startswith(last)
        listed = [ln for c in chunks for ln in c.splitlines() if ln.startswith("TP")]
        assert len(listed) == 296
        assert _user_data(tg)[fh.EDITING_FIELD_KEY] == "targets"
    assert not tg.errors


@pytest.mark.asyncio
async def test_dispatcher_targets_page_two_send_failure_then_retry(
        monkeypatch, db_session):
    """Wide list: page 1 delivered, page 2 rejected -> one retry alert, no
    field armed; pressing again delivers every page and prompts."""
    tg, _actor = _harness(monkeypatch, db_session)
    _fake_trade(monkeypatch)
    targets = [{"price": Decimal(f"{123456789 + i}.12345678"),
                "close_percent": 0.05} for i in range(1, 297)]
    _stage_active(tg, targets=targets)
    fail = {"page": 2}
    original_post = tg.post
    seen = {"send": 0}

    async def flaky_post(endpoint, data=None):
        if endpoint == "sendMessage":
            seen["send"] += 1
            if seen["send"] == fail["page"]:
                raise RuntimeError("page 2 rejected by fixture")
        return await original_post(endpoint, data)

    monkeypatch.setattr(tg, "post", flaky_post)
    async with tg.app:
        sent = await _press(tg, "fwd_parse:edit_field:targets")
        _one_answer(sent, alert=True, contains="تعذّر إرسال الأهداف كاملة")
        assert len(_payloads(sent, "sendMessage")) == 1  # page 1 only
        assert fh.EDITING_FIELD_KEY not in _user_data(tg)

        fail["page"] = -1
        sent = await _press(tg, "fwd_parse:edit_field:targets")
        _one_answer(sent, alert=False)
        chunks = [p["text"] for p in _payloads(sent, "sendMessage")]
        assert [len(c) for c in chunks] == [3498, 3487, 2399]
        assert _user_data(tg)[fh.EDITING_FIELD_KEY] == "targets"
    assert not tg.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["targets", "leverage"])
async def test_dispatcher_edit_request_prompt_failure_then_retry(
        monkeypatch, db_session, field):
    """Targets/Leverage edit request whose prompt edit is rejected: one
    retry alert, nothing armed; the same request then prompts and arms."""
    tg, _actor = _harness(monkeypatch, db_session)
    _fake_trade(monkeypatch)
    _stage_active(tg)
    fail = {"edit": True}
    original_edit = fh.smart_safe_edit

    async def flaky_edit(*args, **kwargs):
        return False if fail["edit"] else await original_edit(*args, **kwargs)

    monkeypatch.setattr(fh, "smart_safe_edit", flaky_edit)
    async with tg.app:
        sent = await _press(tg, f"fwd_parse:edit_field:{field}")
        _one_answer(sent, alert=True, contains="تعذّر عرض موجه التحرير")
        assert fh.EDITING_FIELD_KEY not in _user_data(tg)

        fail["edit"] = False
        sent = await _press(tg, f"fwd_parse:edit_field:{field}")
        _one_answer(sent, alert=False)
        assert _user_data(tg)[fh.EDITING_FIELD_KEY] == field
        assert any(f"Editing Field: {field.title()}" in p["text"]
                   for p in _payloads(sent, "editMessageText"))
    assert not tg.errors
