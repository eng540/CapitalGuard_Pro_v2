"""Y: the Redis persistence codec stores lists and Decimals (a draft/preview holds both), so user_data persists.
X: a live creation conversation owns a review/picker button only in its owner state; in any other state the click is answered."""
import asyncio
import uuid
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.ext import Application

from capitalguard.domain.entities import UserType as UserTypeEntity
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.api.main import _dump_persistence, _load_persistence
from capitalguard.interfaces.telegram import conversation_handlers as ch
from capitalguard.interfaces.telegram import management_handlers as mh
from capitalguard.interfaces.telegram.handlers import register_all_handlers
from capitalguard.interfaces.telegram.keyboards import review_final_keyboard


def test_codec_round_trips_lists_decimals_and_a_real_draft():
    draft = {"rec_creation_draft": {"asset": "BTCUSDT", "entry": D("47000.50"), "targets": [{"price": D("48000"), "close_percent": 50.0}, {"price": D("49000")}],
                                    "token": "t", "target_channel_ids": {1, 2}}, "k": (1, 2), "n": None}
    assert _load_persistence(_dump_persistence(draft)) == draft
    assert _load_persistence(_dump_persistence([1, [2, 3]])) == [1, [2, 3]]
    assert isinstance(_load_persistence(_dump_persistence({"x": D("1.10")}))["x"], D) and str(_load_persistence(_dump_persistence(D("1.10")))) == "1.10"


def test_codec_still_rejects_unknown_types():
    with pytest.raises(TypeError):
        _dump_persistence({"x": object()})


def _buttons():
    return {b.text: b.callback_data for row in review_final_keyboard(str(uuid.uuid4())).inline_keyboard for b in row}


@pytest.fixture
def analyst(db_session):
    return UserRepository(db_session).find_or_create(telegram_id=99411, first_name="A", user_type=UserTypeEntity.ANALYST, is_active=True)


def _dispatch(db_session, analyst, data, state, qid="q1"):
    app = Application.builder().token("123456:TESTTOKEN").build()
    register_all_handlers(app)
    if state is not None:
        conv = next(h for h in app.handlers[0] if getattr(h, "name", None) == "recommendation_creation")
        conv._conversations[(5, 99411)] = state
    q = MagicMock(); q.id = qid; q.data = data; q.answer = AsyncMock()
    q.message = SimpleNamespace(chat=SimpleNamespace(type="private"), chat_id=5, message_id=2)
    upd = SimpleNamespace(callback_query=q, effective_chat=SimpleNamespace(id=5, type="private"), effective_user=SimpleNamespace(id=99411))
    ctx = SimpleNamespace(user_data={}, bot_data={}, application=app, bot=SimpleNamespace())
    asyncio.run(mh.ActionRouter.dispatch(upd, ctx, db_session, analyst))
    return q


@pytest.mark.parametrize("label", ["✅ النشر الآن Publish Now", "❌ إلغاء الإنشاء Cancel Creation", "📝 إضافة ملاحظات Add Notes", "📢 اختيار القنوات Select Channels"])
@pytest.mark.parametrize("state", [ch.AWAITING_CHANNELS, ch.AWAIT_SIGNAL_TEXT, ch.AWAITING_NOTES, ch.AWAITING_PRICES])
def test_a_review_button_is_answered_when_the_live_state_is_not_the_review_state(db_session, analyst, label, state):
    q = _dispatch(db_session, analyst, _buttons()[label], state)
    q.answer.assert_awaited_once()
    assert "لم تعد صالحة" in q.answer.await_args.args[0] and q.answer.await_args.kwargs.get("show_alert") is True


@pytest.mark.parametrize("label", ["✅ النشر الآن Publish Now", "❌ إلغاء الإنشاء Cancel Creation", "📝 إضافة ملاحظات Add Notes", "📢 اختيار القنوات Select Channels"])
def test_the_review_state_still_owns_its_buttons(db_session, analyst, label):
    q = _dispatch(db_session, analyst, _buttons()[label], ch.AWAITING_REVIEW)
    q.answer.assert_not_awaited()


def test_a_channel_picker_button_is_answered_outside_the_picker_state_and_left_alone_inside_it(db_session, analyst):
    from capitalguard.interfaces.telegram.keyboards import CallbackBuilder, CallbackNamespace
    data = CallbackBuilder.create(CallbackNamespace.PUBLICATION, "toggle", "tok", "1")
    assert _dispatch(db_session, analyst, data, ch.AWAITING_REVIEW).answer.await_count == 1
    assert _dispatch(db_session, analyst, data, ch.AWAITING_CHANNELS).answer.await_count == 0


def test_decimal_payload_without_a_value_is_rejected_not_read_as_zero():
    with pytest.raises(ValueError):
        _load_persistence(b"{\"__type__\": \"decimal\"}")
