"""Outputs E: deposited behavioural matrix for the forward-review dispatcher.

Every case drives the REAL registration (``register_all_handlers`` inside the
shared harness) through ``Application.process_update`` -- no handler is called
directly.  The transport fixture enforces Telegram's two hard rules the
reviewer exercised in isolation: one answer per callback query and the
4096-character text limit, and it can refuse a chosen delivery so the
failure/retry paths are exercised for real.  Writes are counted in the test
database (user trades, recommendations, parsing templates); the trade service
is the real ``TradeService``/``CreationService`` pair, so an eligible
Activate/Watch writes exactly one row and every refusal writes none.
"""
import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import func, select
from telegram import CallbackQuery, Message, Update
from telegram.error import BadRequest
from telegram.ext import ConversationHandler

import capitalguard.application.services.creation_service as creation_module
from capitalguard.application.services.creation_service import CreationService
from capitalguard.application.services.publication_outbox_service import (
    PublicationOutboxService,
)
from capitalguard.application.services.trade_service import TradeService
from capitalguard.infrastructure.db.models import (
    ParsingAttempt,
    ParsingTemplate,
    Recommendation,
    UserTrade,
)
from capitalguard.infrastructure.db.repository import RecommendationRepository
from capitalguard.interfaces.telegram import forward_parsing_handler as fh
from tests.test_assigned_analyst_text_creation import harness

pytestmark = pytest.mark.asyncio

EXPIRED = "انتهت جلسة المراجعة القديمة. أعد توجيه الرسالة الأصلية للبدء من جديد."
INVALID_FIELD = "زر تحرير غير صالح؛ افتح البطاقة من جديد."
REDRAW_RETRY = "تعذّر عرض المراجعة المستعادة؛ اضغط الزر من جديد."
SEND_TARGETS_RETRY = "تعذّر إرسال الأهداف كاملة؛ اضغط الزر من جديد."
PROMPT_RETRY = "تعذّر عرض موجه التحرير؛ اضغط الزر من جديد."
WIDE_PRICE = "876543210001.12345678"
MESSAGE_ID = 19
STAGED_KEYS = (
    fh.CURRENT_EDIT_DATA_KEY, fh.ORIGINAL_PARSED_DATA_KEY,
    fh.FORWARD_AUDIT_DATA_KEY, fh.RAW_FORWARDED_TEXT_KEY,
)


class Rig:
    """Harness plus an enforcing/refusing transport and the real writer."""

    def __init__(self, monkeypatch, db_session):
        self.db = db_session
        self.tg, self.actor, *_ = harness(monkeypatch, db_session, "owner")
        self.failures = []          # [predicate(endpoint, payload), remaining]
        self.snapshots = []         # (endpoint, user_data copy at delivery)
        answered = set()
        original_post = self.tg.post

        async def post(endpoint, data=None):
            payload = dict(data or {})
            if endpoint == "answerCallbackQuery":
                cid = payload.get("callback_query_id")
                assert cid not in answered, "duplicate answer for one callback query"
                answered.add(cid)
            text = payload.get("text")
            if isinstance(text, str):
                assert len(text) <= 4096, f"{endpoint} text exceeds Telegram limit"
            self.snapshots.append(
                (endpoint, dict(self.tg.app.user_data.get(self.tg.chat.id) or {})))
            for failure in self.failures:
                if failure[1] > 0 and failure[0](endpoint, payload):
                    failure[1] -= 1
                    raise BadRequest("fixture transport refusal")
            return await original_post(endpoint, data)

        self.tg.post = post
        # Arrival capture is a post-commit background network task; the
        # dispatcher contract under test is the synchronous write.
        monkeypatch.setattr(creation_module, "_capture_and_store_arrival", AsyncMock())
        repo = RecommendationRepository()
        notifier = SimpleNamespace(
            post_to_channel=AsyncMock(side_effect=AssertionError("external post forbidden")),
            edit_recommendation_card_by_ids=AsyncMock(return_value=True),
        )
        price = SimpleNamespace(get_cached_price=AsyncMock(return_value=102.0))
        writer = CreationService(repo, notifier, Mock(), price,
                                 outbox_service=PublicationOutboxService(repo, notifier))
        monkeypatch.setattr(writer, "schedule_activation_after_commit", Mock())
        trade = TradeService(repo, notifier, Mock(), price, writer, Mock())
        monkeypatch.setattr(fh, "get_service", lambda *a, **k: trade)

    async def __aenter__(self):
        await self.tg.app.__aenter__()
        return self

    async def __aexit__(self, *exc):
        return await self.tg.app.__aexit__(*exc)

    @property
    def user_data(self):
        return self.tg.app.user_data[self.tg.chat.id]

    def conversation_states(self):
        """Live PTB conversation states for this chat/user (END removes them)."""
        states = []
        for group in self.tg.app.handlers.values():
            for handler in group:
                if isinstance(handler, ConversationHandler):
                    for key, state in handler._conversations.items():
                        if self.tg.chat.id in key:
                            states.append(state)
        return states

    def fail(self, predicate, times=1):
        self.failures.append([predicate, times])

    async def press(self, data, message_id=MESSAGE_ID, text="card"):
        mark, emark, smark = len(self.tg.sent), len(self.tg.errors), len(self.snapshots)
        self.tg.next_id += 1
        msg = Message(message_id, self.tg.now, self.tg.chat,
                      from_user=self.tg.bot_user, text=text)
        msg.set_bot(self.tg.app.bot)
        query = CallbackQuery(str(self.tg.next_id), self.tg.actor, "fixture",
                              message=msg, data=data)
        query.set_bot(self.tg.app.bot)
        await self.tg.app.process_update(Update(self.tg.next_id, callback_query=query))
        return Slice(self.tg.sent[mark:], self.tg.errors[emark:],
                     self.snapshots[smark:])


class Slice:
    def __init__(self, sent, errors, snapshots):
        self.sent, self.errors, self.snapshots = sent, errors, snapshots

    def answers(self):
        return [p for ep, p in self.sent if ep == "answerCallbackQuery"]

    def edits(self):
        return [p for ep, p in self.sent if ep == "editMessageText"]

    def sends(self):
        return [p for ep, p in self.sent if ep == "sendMessage"]

    def assert_single_answer(self, alert=False, text=None):
        answers = self.answers()
        assert len(answers) == 1, self.sent
        assert bool(answers[0].get("show_alert")) is alert
        if text is not None:
            assert answers[0].get("text") == text
        return answers[0]

    def assert_no_edit_or_send(self):
        assert not self.edits() and not self.sends(), self.sent


def counts(db):
    return tuple(db.scalar(select(func.count()).select_from(model))
                 for model in (UserTrade, Recommendation, ParsingTemplate))


def live_data(targets=None):
    return {
        "asset": "BTCUSDT", "side": "LONG",
        "entry": Decimal("100"), "stop_loss": Decimal("95"),
        "targets": targets if targets is not None
        else [{"price": Decimal("110"), "close_percent": 100.0}],
        "market": "Futures",
    }


def seed_live(rig, targets=None):
    data = live_data(targets)
    rig.user_data.update({
        fh.CURRENT_EDIT_DATA_KEY: copy.deepcopy(data),
        fh.ORIGINAL_PARSED_DATA_KEY: copy.deepcopy(data),
        fh.FORWARD_AUDIT_DATA_KEY: {
            "channel_info": {"id": -100840120, "title": "قناة مصدر تجريبية"},
            "original_published_at": datetime.now(timezone.utc) - timedelta(hours=1),
        },
        fh.ORIGINAL_MESSAGE_ID_KEY: MESSAGE_ID,
        fh.RAW_FORWARDED_TEXT_KEY: "BTCUSDT LONG Futures entry 100 stop 95 target 110",
    })
    return data


def stored_result(targets=None):
    return {
        "asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "95",
        "targets": targets if targets is not None
        else [{"price": "110", "close_percent": 100.0}],
        "market": "FUTURES",
    }


def add_attempt(rig, result="default", was_corrected=False):
    attempt = ParsingAttempt(
        user_id=rig.actor.id,
        raw_content="BTCUSDT LONG Futures entry 100 stop 95 target 110",
        result_data=stored_result() if result == "default" else result,
        was_successful=True, was_corrected=was_corrected,
        corrections_diff={"entry": {"old": "99", "new": "100"}} if was_corrected else None,
    )
    rig.db.add(attempt)
    rig.db.flush()
    return attempt


def targets_296(wide=False):
    targets = []
    for i in range(1, 297):
        price = WIDE_PRICE if wide else str(100 + i)
        targets.append({"price": price, "close_percent": None})
    targets[149] = {"price": "250", "close_percent": None}       # TP150
    targets[295] = {"price": "999", "close_percent": 100.0}      # TP296
    return targets


def expected_target_lines(wide=False):
    lines = []
    for i, target in enumerate(targets_296(wide), 1):
        share = target["close_percent"]
        lines.append(f"TP{i}: {target['price']}"
                     + (f"@{share}%" if share is not None else ""))
    return lines


# --- expired sessions: both shapes, one explicit alert, nothing else -------

@pytest.mark.parametrize("shape", ["no_attempt_ref", "attempt_without_row",
                                   "attempt_without_result"])
async def test_expired_callback_single_alert_no_edit_no_write(monkeypatch, db_session, shape):
    rig = Rig(monkeypatch, db_session)
    if shape == "attempt_without_row":
        rig.user_data[fh.PARSING_ATTEMPT_ID_KEY] = 999999
    elif shape == "attempt_without_result":
        rig.user_data[fh.PARSING_ATTEMPT_ID_KEY] = add_attempt(rig, result=None).id
    async with rig:
        for _ in range(2):
            result = await rig.press("fwd_parse:cf:activate")
            # END, directly: no live conversation state after every press.
            assert rig.conversation_states() == []
            result.assert_single_answer(alert=True, text=EXPIRED)
            result.assert_no_edit_or_send()
    result.assert_no_edit_or_send()
    assert not result.errors
    assert counts(db_session) == (0, 0, 0)
    assert fh.CURRENT_EDIT_DATA_KEY not in rig.user_data
    assert fh.PARSING_ATTEMPT_ID_KEY not in rig.user_data


# --- bare EDIT_FIELD: one invalid-button alert, review state survives ------

async def test_bare_edit_field_alerts_once_and_review_continues(monkeypatch, db_session):
    rig = Rig(monkeypatch, db_session)
    seed_live(rig)
    async with rig:
        bare = await rig.press("fwd_parse:edit_field")
        bare.assert_single_answer(alert=True, text=INVALID_FIELD)
        bare.assert_no_edit_or_send()
        assert fh.EDITING_FIELD_KEY not in rig.user_data
        assert counts(db_session) == (0, 0, 0)
        # Still in AWAIT_REVIEW: the same card's real button works next.
        valid = await rig.press("fwd_parse:edit_field:leverage")
    valid.assert_single_answer(alert=False)
    assert "Editing Field: Leverage" in valid.edits()[0]["text"]
    assert rig.user_data[fh.EDITING_FIELD_KEY] == "leverage"
    assert not bare.errors and not valid.errors
    assert counts(db_session) == (0, 0, 0)


# --- save-template: nominal save/discard and rejected replies --------------

@pytest.mark.parametrize("action,expected_text,templates", [
    ("cf", "submitted for review", 1),
    ("cn", "Template suggestion discarded.", 0),
])
async def test_template_save_and_discard_single_early_ack(
        monkeypatch, db_session, action, expected_text, templates):
    rig = Rig(monkeypatch, db_session)
    attempt = add_attempt(rig, was_corrected=True)
    async with rig:
        result = await rig.press(f"save_template:{action}:{attempt.id}",
                                 text="Save this format?")
    # The acknowledgement is the FIRST delivery, before edit and reply.
    assert result.sent[0][0] == "answerCallbackQuery"
    result.assert_single_answer(alert=False)
    assert len(result.edits()) == 1
    assert result.edits()[0].get("reply_markup") is None
    assert expected_text in result.sends()[0]["text"]
    assert not result.errors
    assert counts(db_session) == (0, 0, templates)


@pytest.mark.parametrize("shape", ["discard_reply_refused", "save_reply_refused",
                                   "invalid_save_error_reply",
                                   "save_error_reply_refused", "malformed_id"])
async def test_template_rejected_replies_still_single_early_ack(
        monkeypatch, db_session, shape):
    rig = Rig(monkeypatch, db_session)
    attempt = add_attempt(
        rig, was_corrected=shape not in ("invalid_save_error_reply",
                                         "save_error_reply_refused"))
    data = f"save_template:{'cn' if shape == 'discard_reply_refused' else 'cf'}:{attempt.id}"
    if shape == "malformed_id":
        data = "save_template:cf:not-a-number"
    if shape in ("discard_reply_refused", "save_reply_refused",
                 "save_error_reply_refused"):
        rig.fail(lambda ep, p: ep == "sendMessage")
    async with rig:
        result = await rig.press(data, text="Save this format?")
    assert result.sent[0][0] == "answerCallbackQuery"
    result.assert_single_answer(alert=False)
    attempted = [ep for ep, _ in result.snapshots]
    assert attempted[0] == "answerCallbackQuery", attempted
    if shape in ("discard_reply_refused", "save_reply_refused",
                 "save_error_reply_refused"):
        # The refused reply was attempted only after the ACK (and edit).
        assert attempted == ["answerCallbackQuery", "editMessageText",
                             "sendMessage"] or attempted[:3] == [
            "answerCallbackQuery", "editMessageText", "sendMessage"], attempted
    if shape == "discard_reply_refused":
        assert len(result.errors) == 1 and counts(db_session) == (0, 0, 0)
    elif shape == "save_reply_refused":
        # The template write committed before the refused success reply;
        # the handler's error reply is then delivered, ack already sent.
        assert "Error submitting template suggestion" in result.sends()[0]["text"]
        assert not result.errors and counts(db_session) == (0, 0, 1)
    elif shape == "save_error_reply_refused":
        assert len(result.errors) == 1 and counts(db_session) == (0, 0, 0)
    elif shape == "invalid_save_error_reply":
        assert "Error submitting template suggestion" in result.sends()[0]["text"]
        assert not result.errors and counts(db_session) == (0, 0, 0)
    else:
        assert "Template suggestion discarded." in result.sends()[0]["text"]
        assert not result.errors and counts(db_session) == (0, 0, 0)


# --- recovery: staged redraw, old Confirm never writes, explicit one does --

@pytest.mark.parametrize("stored_message_id", [False, True])
async def test_recovery_staged_redraw_then_explicit_confirm_writes_once(
        monkeypatch, db_session, stored_message_id):
    rig = Rig(monkeypatch, db_session)
    attempt = add_attempt(rig)
    rig.user_data[fh.PARSING_ATTEMPT_ID_KEY] = attempt.id
    if stored_message_id:
        rig.user_data[fh.ORIGINAL_MESSAGE_ID_KEY] = MESSAGE_ID
    async with rig:
        old_confirm = await rig.press("fwd_parse:cf:activate")
        old_confirm.assert_single_answer(alert=False)
        assert len(old_confirm.edits()) == 1
        assert "Session recovered" in old_confirm.edits()[0]["text"]
        assert old_confirm.edits()[0]["message_id"] == MESSAGE_ID
        # Staged keys were invisible to the transport during the redraw...
        for ep, snapshot in old_confirm.snapshots:
            if ep != "editMessageText":
                continue
            for key in STAGED_KEYS:
                assert key not in snapshot, (ep, key)
            if not stored_message_id:
                assert fh.ORIGINAL_MESSAGE_ID_KEY not in snapshot
        # ...and published only after it succeeded.  Both id shapes keep 19.
        assert rig.user_data[fh.ORIGINAL_MESSAGE_ID_KEY] == MESSAGE_ID
        for key in STAGED_KEYS:
            assert key in rig.user_data, key
        assert rig.user_data[fh.CURRENT_EDIT_DATA_KEY]["targets"] == [
            {"price": Decimal("110"), "close_percent": 100.0}]
        assert counts(db_session) == (0, 0, 0)      # old Confirm wrote nothing
        explicit = await rig.press("fwd_parse:cf:activate")
    explicit.assert_single_answer(alert=False)
    assert "Activated successfully" in explicit.edits()[0]["text"]
    assert not old_confirm.errors and not explicit.errors
    trades = db_session.scalars(select(UserTrade)).all()
    assert len(trades) == 1 and trades[0].status.value == "PENDING_ACTIVATION"
    assert counts(db_session)[1:] == (0, 0)


@pytest.mark.parametrize("stored_message_id", [False, True])
async def test_recovery_redraw_refused_twice_then_retry_and_confirm(
        monkeypatch, db_session, stored_message_id):
    rig = Rig(monkeypatch, db_session)
    rig.user_data[fh.PARSING_ATTEMPT_ID_KEY] = add_attempt(rig).id
    if stored_message_id:
        rig.user_data[fh.ORIGINAL_MESSAGE_ID_KEY] = MESSAGE_ID
    rig.fail(lambda ep, p: ep == "editMessageText", times=2)
    async with rig:
        for _ in range(2):
            refused = await rig.press("fwd_parse:cf:activate")
            refused.assert_single_answer(alert=True, text=REDRAW_RETRY)
            assert not refused.sends() and not refused.errors
            for ep, snapshot in refused.snapshots:
                if ep != "editMessageText":
                    continue
                for key in STAGED_KEYS:
                    assert key not in snapshot, (ep, key)
                if not stored_message_id:
                    assert fh.ORIGINAL_MESSAGE_ID_KEY not in snapshot
            # Nothing staged was published, so the stale press cannot act.
            for key in STAGED_KEYS:
                assert key not in rig.user_data, key
            if not stored_message_id:
                assert fh.ORIGINAL_MESSAGE_ID_KEY not in rig.user_data
            assert counts(db_session) == (0, 0, 0)
        recovered = await rig.press("fwd_parse:cf:activate")
        recovered.assert_single_answer(alert=False)
        for ep, snapshot in recovered.snapshots:
            if ep != "editMessageText":
                continue
            for key in STAGED_KEYS:
                assert key not in snapshot, (ep, key)
            if not stored_message_id:
                assert fh.ORIGINAL_MESSAGE_ID_KEY not in snapshot
        for key in STAGED_KEYS:
            assert key in rig.user_data, key
        assert "Session recovered" in recovered.edits()[0]["text"]
        assert rig.user_data[fh.ORIGINAL_MESSAGE_ID_KEY] == MESSAGE_ID
        assert counts(db_session) == (0, 0, 0)
        explicit = await rig.press("fwd_parse:cf:activate")
    explicit.assert_single_answer(alert=False)
    assert len(db_session.scalars(select(UserTrade)).all()) == 1


# --- live and recovered controls --------------------------------------------

@pytest.mark.parametrize("data,needle,armed,writes", [
    ("fwd_parse:edit_field:asset", "Editing Field: Asset", "asset", 0),
    ("fwd_parse:edit_field:side", "Editing Field: Side", "side", 0),
    ("fwd_parse:edit_field:entry", "Editing Field: Entry", "entry", 0),
    ("fwd_parse:edit_field:stop_loss", "Editing Field: Stop Loss", "stop_loss", 0),
    ("fwd_parse:edit_field:targets", "Editing Field: Targets", "targets", 0),
    ("fwd_parse:edit_field:leverage", "Editing Field: Leverage", "leverage", 0),
    ("fwd_parse:cf:activate", "Activated successfully", None, 1),
    ("fwd_parse:watch:watch", "Added to Watchlist successfully", None, 1),
    ("fwd_parse:cn:discard", "Operation cancelled.", None, 0),
])
async def test_live_controls_single_ack(monkeypatch, db_session, data, needle, armed, writes):
    rig = Rig(monkeypatch, db_session)
    seed_live(rig)
    async with rig:
        result = await rig.press(data)
    result.assert_single_answer(alert=False)
    assert needle in result.edits()[-1]["text"]
    if data.endswith(":targets"):
        assert "TP1: 110@100.0%" in result.sends()[0]["text"]
    if armed:
        assert rig.user_data[fh.EDITING_FIELD_KEY] == armed
    assert not result.errors
    trades = db_session.scalars(select(UserTrade)).all()
    assert len(trades) == writes
    if writes:
        expected = "WATCHLIST" if ":watch:" in data else "PENDING_ACTIVATION"
        assert trades[0].status.value == expected
    assert counts(db_session)[1:] == (0, 0)


@pytest.mark.parametrize("data,needle,writes", [
    ("fwd_parse:edit_field:targets", "Editing Field: Targets", 0),
    ("fwd_parse:edit_field:leverage", "Editing Field: Leverage", 0),
    ("fwd_parse:cf:activate", "Activated successfully", 1),
    ("fwd_parse:watch:watch", "PUBLISH_TIME_MISSING", 0),
    ("fwd_parse:cn:discard", "Operation cancelled.", 0),
])
async def test_recovered_controls_single_ack(monkeypatch, db_session, data, needle, writes):
    rig = Rig(monkeypatch, db_session)
    rig.user_data[fh.PARSING_ATTEMPT_ID_KEY] = add_attempt(rig).id
    async with rig:
        recovered = await rig.press("fwd_parse:cf:activate")   # redraw only
        recovered.assert_single_answer(alert=False)
        assert counts(db_session) == (0, 0, 0)
        result = await rig.press(data)
    result.assert_single_answer(alert=False)
    assert needle in result.edits()[-1]["text"]
    assert not result.errors
    assert len(db_session.scalars(select(UserTrade)).all()) == writes
    assert counts(db_session)[1:] == (0, 0)


async def test_unknown_action_single_ack_no_edit_no_write(monkeypatch, db_session):
    rig = Rig(monkeypatch, db_session)
    seed_live(rig)
    async with rig:
        result = await rig.press("fwd_parse:zz:unknown")
    result.assert_single_answer(alert=False)
    result.assert_no_edit_or_send()
    assert not result.errors and counts(db_session) == (0, 0, 0)


# --- precise 296-target output, normal and wide, live and recovered --------

@pytest.mark.parametrize("wide", [False, True])
@pytest.mark.parametrize("origin", ["live", "recovered-stored-id",
                                    "recovered-unstored-id"])
async def test_precise_296_targets_pages_and_keyboard(
        monkeypatch, db_session, wide, origin):
    rig = Rig(monkeypatch, db_session)
    async with rig:
        if origin == "live":
            seed_live(rig, targets=[{"price": Decimal(t["price"]),
                                     "close_percent": t["close_percent"]}
                                    for t in targets_296(wide)])
        else:
            attempt = add_attempt(rig, result=stored_result(targets_296(wide)))
            rig.user_data[fh.PARSING_ATTEMPT_ID_KEY] = attempt.id
            if origin == "recovered-stored-id":
                rig.user_data[fh.ORIGINAL_MESSAGE_ID_KEY] = MESSAGE_ID
            recovered = await rig.press("fwd_parse:cf:activate")
            recovered.assert_single_answer(alert=False)
            keyboard = recovered.edits()[0]["reply_markup"]
            buttons = [b for row in keyboard.inline_keyboard for b in row]
            assert len(buttons) == 17
            assert all(1 <= len(b.callback_data.encode()) <= 64 for b in buttons)
            assert any("بقية الأهداف (288)" in b.text for b in buttons)
            assert rig.user_data[fh.ORIGINAL_MESSAGE_ID_KEY] == MESSAGE_ID
            assert counts(db_session) == (0, 0, 0)
            assert not recovered.errors
        pressed = await rig.press("fwd_parse:edit_field:targets")
    pressed.assert_single_answer(alert=False)
    pages = [p["text"] for p in pressed.sends()]
    assert [len(page) for page in pages] == ([3481, 3490, 1496] if wide else [3177])
    lines = [line for page in pages for line in page.split("\n")
             if line.startswith("TP")]
    assert lines == expected_target_lines(wide)      # all 296, in order, exact
    assert "TP150: 250" in pages[1 if wide else 0]
    assert "TP296: 999@100.0%" in pages[-1]
    if wide:
        assert f"TP1: {WIDE_PRICE}" in pages[0]
    assert "..." not in "\n".join(pages)
    assert "Editing Field: Targets" in pressed.edits()[-1]["text"]
    assert rig.user_data[fh.EDITING_FIELD_KEY] == "targets"
    assert not pressed.errors
    assert counts(db_session) == (0, 0, 0)


# --- delivery failure / retry: page 2 and both prompts ---------------------

async def test_targets_page_two_refusal_alerts_and_retry_works(monkeypatch, db_session):
    rig = Rig(monkeypatch, db_session)
    seed_live(rig, targets=[{"price": Decimal(t["price"]),
                             "close_percent": t["close_percent"]}
                            for t in targets_296(wide=True)])
    rig.fail(lambda ep, p: ep == "sendMessage"
             and not str(p.get("text", "")).startswith("الأهداف"))
    async with rig:
        refused = await rig.press("fwd_parse:edit_field:targets")
        refused.assert_single_answer(alert=True, text=SEND_TARGETS_RETRY)
        assert len(refused.sends()) == 1 and not refused.edits()
        assert fh.EDITING_FIELD_KEY not in rig.user_data
        assert counts(db_session) == (0, 0, 0)
        retry = await rig.press("fwd_parse:edit_field:targets")
    retry.assert_single_answer(alert=False)
    assert [len(p["text"]) for p in retry.sends()] == [3481, 3490, 1496]
    assert rig.user_data[fh.EDITING_FIELD_KEY] == "targets"
    assert not refused.errors and not retry.errors


@pytest.mark.parametrize("field", ["targets", "leverage"])
async def test_prompt_refusal_alerts_without_arming_and_retry_works(
        monkeypatch, db_session, field):
    rig = Rig(monkeypatch, db_session)
    seed_live(rig)
    rig.fail(lambda ep, p: ep == "editMessageText")
    async with rig:
        refused = await rig.press(f"fwd_parse:edit_field:{field}")
        refused.assert_single_answer(alert=True, text=PROMPT_RETRY)
        assert fh.EDITING_FIELD_KEY not in rig.user_data
        assert counts(db_session) == (0, 0, 0)
        retry = await rig.press(f"fwd_parse:edit_field:{field}")
    retry.assert_single_answer(alert=False)
    assert f"Editing Field: {field.title()}" in retry.edits()[-1]["text"]
    assert rig.user_data[fh.EDITING_FIELD_KEY] == field
    assert not refused.errors and not retry.errors


# --- armed correction input through the same dispatcher ---------------------

@pytest.mark.parametrize("field,value,check", [
    ("leverage", "20", ("leverage_x", 20)),
    ("targets", "115@100", ("targets", [{"price": Decimal("115"),
                                         "close_percent": 100.0}])),
])
async def test_correction_value_redraws_without_write(
        monkeypatch, db_session, field, value, check):
    rig = Rig(monkeypatch, db_session)
    seed_live(rig)
    async with rig:
        pressed = await rig.press(f"fwd_parse:edit_field:{field}")
        pressed.assert_single_answer(alert=False)
        mark = len(rig.tg.sent)
        await rig.tg.text(value)
        delivered = rig.tg.sent[mark:]
    assert any(ep == "deleteMessage" for ep, _ in delivered)
    edits = [p for ep, p in delivered if ep == "editMessageText"]
    assert "Value updated" in edits[-1]["text"]
    assert rig.user_data[fh.CURRENT_EDIT_DATA_KEY][check[0]] == check[1]
    assert fh.EDITING_FIELD_KEY not in rig.user_data
    assert counts(db_session) == (0, 0, 0)
