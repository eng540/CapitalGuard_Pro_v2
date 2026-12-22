"""A review card whose creation conversation holds no live state (a restart clears it while the draft is restored from
persisted user_data) used to swallow Publish Now and Cancel Creation: no dialog, no message, no publish. The router now answers.
Also: the preview shows a Decimal price without trailing zeros."""
import asyncio
import uuid
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from capitalguard.interfaces.telegram.handlers import register_all_handlers  # noqa: F401
from capitalguard.domain.entities import UserType as UserTypeEntity
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.telegram import management_handlers as mh
from capitalguard.interfaces.telegram import conversation_handlers as ch
from capitalguard.interfaces.telegram.keyboards import review_final_keyboard

ACTIVE = "capitalguard.interfaces.telegram.conversation_handlers._creation_conversation_active"


def _buttons():
    return {b.text: b.callback_data for row in review_final_keyboard(str(uuid.uuid4())).inline_keyboard for b in row}


def _query(data, qid="q1"):
    q = MagicMock()
    q.id = qid
    q.data = data
    q.answer = AsyncMock()
    q.message = SimpleNamespace(chat=SimpleNamespace(type="private"), chat_id=1, message_id=2)
    return q


def _ctx(draft=True):
    ud = {"rec_creation_draft": {"token": "t" * 20}} if draft else {}
    return SimpleNamespace(user_data=ud, bot_data={}, bot=SimpleNamespace(username="B", send_message=AsyncMock(), edit_message_text=AsyncMock()))


@pytest.fixture
def analyst(db_session):
    return UserRepository(db_session).find_or_create(telegram_id=99301, first_name="A", user_type=UserTypeEntity.ANALYST, is_active=True)


def _dispatch(db_session, analyst, label, ctx, active, qid="q1"):
    q = _query(_buttons()[label], qid)
    upd = SimpleNamespace(callback_query=q, effective_chat=SimpleNamespace(type="private"))
    with patch(ACTIVE, return_value=active):
        asyncio.run(mh.ActionRouter.dispatch(upd, ctx, db_session, analyst))
    return q


@pytest.mark.parametrize("label", ["✅ النشر الآن Publish Now", "❌ إلغاء الإنشاء Cancel Creation", "📝 إضافة ملاحظات Add Notes", "📢 اختيار القنوات Select Channels"])
@pytest.mark.parametrize("draft", [True, False])
def test_card_without_a_live_conversation_gets_the_stale_alert(db_session, analyst, label, draft):
    # draft=True is the restart case: the draft is restored from persisted user_data, the conversation state is gone.
    q = _dispatch(db_session, analyst, label, _ctx(draft=draft), active=False)
    q.answer.assert_awaited_once()
    assert "لم تعد صالحة" in q.answer.await_args.args[0] and q.answer.await_args.kwargs.get("show_alert") is True


@pytest.mark.parametrize("label", ["✅ النشر الآن Publish Now", "❌ إلغاء الإنشاء Cancel Creation", "📝 إضافة ملاحظات Add Notes", "📢 اختيار القنوات Select Channels"])
def test_live_conversation_is_left_alone_by_the_router(db_session, analyst, label):
    q = _dispatch(db_session, analyst, label, _ctx(), active=True)
    q.answer.assert_not_awaited()


@pytest.mark.parametrize("label", ["✅ النشر الآن Publish Now", "❌ إلغاء الإنشاء Cancel Creation"])
def test_a_callback_the_review_handler_already_answered_is_not_answered_again(db_session, analyst, label):
    # The review handler ends the conversation (publish/cancel), so by the time group 1 runs it is no longer active.
    ctx = _ctx(draft=False)
    ctx.user_data[ch.REVIEW_ANSWERED_KEY] = "q9"
    q = _dispatch(db_session, analyst, label, ctx, active=False, qid="q9")
    q.answer.assert_not_awaited()
    assert ch.REVIEW_ANSWERED_KEY not in ctx.user_data
    # a different callback id is not covered by that marker
    ctx2 = _ctx(draft=False)
    ctx2.user_data[ch.REVIEW_ANSWERED_KEY] = "q9"
    q2 = _dispatch(db_session, analyst, label, ctx2, active=False, qid="q10")
    q2.answer.assert_awaited_once()


def _raw(db_session, analyst, data, ctx, active, qid="q1"):
    q = _query(data, qid)
    upd = SimpleNamespace(callback_query=q, effective_chat=SimpleNamespace(type="private"))
    with patch(ACTIVE, return_value=active):
        asyncio.run(mh.ActionRouter.dispatch(upd, ctx, db_session, analyst))
    return q


def test_channel_picker_buttons_without_a_live_conversation_get_the_alert(db_session, analyst):
    from capitalguard.interfaces.telegram.keyboards import CallbackBuilder, CallbackNamespace
    cb = CallbackBuilder.create(CallbackNamespace.PUBLICATION, "publish_selected", "t" * 12)
    q = _raw(db_session, analyst, cb, _ctx(), active=False)
    q.answer.assert_awaited_once()
    assert "لم تعد صالحة" in q.answer.await_args.args[0]
    q2 = _raw(db_session, analyst, cb, _ctx(), active=True)
    q2.answer.assert_not_awaited()
    ctx = _ctx(draft=False)
    ctx.user_data[ch.REVIEW_ANSWERED_KEY] = "q5"
    q3 = _raw(db_session, analyst, cb, ctx, active=False, qid="q5")
    q3.answer.assert_not_awaited()


@pytest.mark.parametrize("data", ["method_quick", "asset_ETHUSDT", "side_LONG", "market_Futures", "market_back", "type_MARKET"])
@pytest.mark.parametrize("active", [True, False])
def test_wizard_buttons_are_answered_only_when_no_conversation_is_live(data, active):
    q = _query(data)
    upd = SimpleNamespace(callback_query=q, effective_chat=SimpleNamespace(type="private"))
    with patch(ACTIVE, return_value=active):
        asyncio.run(mh.on_orphan_wizard_callback(upd, _ctx(draft=False)))
    assert q.answer.await_count == (0 if active else 1)


def test_wizard_fallback_is_registered_for_every_wizard_callback_prefix():
    import re
    from telegram.ext import Application, CallbackQueryHandler
    app = Application.builder().token("1:" + "A" * 35).build()
    mh.register_management_handlers(app)
    pats = [h.pattern for h in app.handlers[1] if isinstance(h, CallbackQueryHandler) and getattr(h.callback, "__name__", "") == "on_orphan_wizard_callback"]
    assert len(pats) == 1
    for data in ("method_quick", "asset_BTC", "side_LONG", "market_Spot", "type_LIMIT"):
        assert pats[0].match(data), data
    assert not pats[0].match("rec:publish:abc") and not pats[0].match("txtrec:ok:1")


def test_numeric_rec_id_publish_style_actions_still_reach_management(db_session, analyst):
    from capitalguard.interfaces.telegram.keyboards import CallbackBuilder, CallbackNamespace
    cb = CallbackBuilder.create(CallbackNamespace.RECOMMENDATION, "cancel", 5)
    upd = SimpleNamespace(callback_query=_query(cb), effective_chat=SimpleNamespace(type="private"))
    with patch(ACTIVE, return_value=False), patch.object(mh.PortfolioController, "handle_immediate_action", new_callable=AsyncMock) as imm:
        asyncio.run(mh.ActionRouter.dispatch(upd, _ctx(draft=False), db_session, analyst))
    imm.assert_awaited_once()


def test_review_handler_records_the_callback_id_before_anything_else():
    import inspect
    src = inspect.getsource(ch.review_handler)
    assert src.index("await query.answer()") < src.index("REVIEW_ANSWERED_KEY] = getattr(query") < src.index("handle_timeout(")


def test_preview_price_has_no_trailing_zeros():
    from capitalguard.interfaces.telegram.text_signal_handler import _fmt
    assert _fmt(D("1422.10000000")) == "1422.1"
    assert _fmt(D("1400.00000000")) == "1400"
    assert _fmt(1400.0) == "1400" and _fmt(0.00012) == "0.00012" and _fmt(D("1424.08")) == "1424.08"
    assert _fmt(D("1000")) == "1000" and _fmt(D("1E+3")) == "1000" and _fmt(0) == "0"


def test_channel_picker_handler_records_the_callback_id_too():
    import inspect
    src = inspect.getsource(ch.channel_picker_handler)
    assert src.index("await query.answer()") < src.index("REVIEW_ANSWERED_KEY] = getattr(query") < src.index("handle_timeout(")
