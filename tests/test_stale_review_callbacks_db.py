"""Executed isolated-DB checks for a revived (stale) creation review card, and the notes service's ownership behavior.

Real handlers and the real LifecycleService methods run against the per-test SQLite session. No live data.
A stub carries only what those methods use (repo, notify_reply, _commit_and_dispatch); the method bodies are the real ones.
"""
import asyncio
import types
import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from capitalguard.interfaces.telegram.handlers import register_all_handlers  # noqa: F401  (import order)
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.domain.entities import UserType as UserTypeEntity
from capitalguard.infrastructure.db.models import OrderTypeEnum, Recommendation, RecommendationEvent, RecommendationStatusEnum
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from capitalguard.interfaces.telegram import management_handlers as mh
from capitalguard.interfaces.telegram.keyboards import review_final_keyboard
from capitalguard.interfaces.telegram.schemas import TypedCallback


def _rec(session, analyst):
    r = Recommendation(analyst_id=analyst.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
                       targets=[{"price": "105", "close_percent": 100.0}], status=RecommendationStatusEnum.PENDING,
                       order_type=OrderTypeEnum.LIMIT, market="Futures", is_shadow=False, notes="orig")
    session.add(r)
    session.flush()
    return r


@pytest.fixture
def world(db_session):
    users = UserRepository(db_session)
    a = users.find_or_create(telegram_id=99201, first_name="A", user_type=UserTypeEntity.ANALYST, is_active=True)
    b = users.find_or_create(telegram_id=99202, first_name="B", user_type=UserTypeEntity.ANALYST, is_active=True)
    ra, rb = _rec(db_session, a), _rec(db_session, b)
    return SimpleNamespace(s=db_session, a=a, b=b, ra=ra, rb=rb)


def _snap(s):
    rows = s.query(Recommendation.id, Recommendation.notes, Recommendation.status, Recommendation.entry, Recommendation.stop_loss,
                   Recommendation.exit_strategy if hasattr(Recommendation, "exit_strategy") else Recommendation.id).order_by(Recommendation.id).all()
    return [tuple(map(str, r)) for r in rows], s.query(RecommendationEvent).count()


def _lifecycle(session):
    stub = SimpleNamespace(repo=RecommendationRepository(), notify_reply=AsyncMock(), _commit_and_dispatch=AsyncMock())
    for name in ("update_entry_and_notes_async", "set_exit_strategy_async", "update_sl_for_user_async", "update_targets_for_user_async"):
        setattr(stub, name, types.MethodType(getattr(LifecycleService, name), stub))
    return stub


def _query(data):
    q = MagicMock()
    q.data = data
    q.answer = AsyncMock()
    q.message = SimpleNamespace(chat=SimpleNamespace(type="private"), chat_id=1, message_id=2)
    return q


def _ctx():
    bot = SimpleNamespace(username="TestBot", send_message=AsyncMock(), edit_message_text=AsyncMock())
    return SimpleNamespace(user_data={}, bot_data={}, bot=bot)


def _review_buttons():
    token = str(uuid.uuid4())
    return {b.text: b.callback_data for row in review_final_keyboard(token).inline_keyboard for b in row}


def test_real_review_tokens_never_yield_a_numeric_rec_id():
    for _ in range(2000):
        for cb in _review_buttons().values():
            assert TypedCallback.parse(cb).get_int(0) is None


@pytest.mark.parametrize("label", ["✅ اعتماد ونشر", "📢 اختيار القنوات", "📝 إضافة ملاحظات", "❌ إلغاء الإنشاء"])
def test_each_stale_review_button_mutates_nothing(world, label):
    cb = _review_buttons()[label]
    before = _snap(world.s)
    ctx = _ctx()
    life = _lifecycle(world.s)
    upd = SimpleNamespace(callback_query=_query(cb), effective_chat=SimpleNamespace(type="private"))
    with patch.object(mh, "get_service", return_value=life), \
         patch.object(mh.PortfolioController, "_refresh_panel_after_action", new_callable=AsyncMock), \
         patch("capitalguard.application.services.creation_service.CreationService.create_and_publish_recommendation_async", new_callable=AsyncMock) as create:
        asyncio.run(mh.ActionRouter.dispatch(upd, ctx, world.s, world.a))
    world.s.flush()
    assert _snap(world.s) == before
    create.assert_not_called()


def _dispatch_add_notes(world, ctx):
    life = _lifecycle(world.s)
    q = _query(_review_buttons()["📝 إضافة ملاحظات"])
    upd = SimpleNamespace(callback_query=q, effective_chat=SimpleNamespace(type="private"))
    with patch.object(mh, "get_service", return_value=life), patch.object(mh, "safe_edit_message", new_callable=AsyncMock) as edit:
        asyncio.run(mh.ActionRouter.dispatch(upd, ctx, world.s, world.a))
    return q, edit


def test_review_add_notes_with_a_live_draft_is_left_to_the_creation_conversation(world):
    # Before: the management router also took this click, stored an input state with rec_id None and rewrote the card,
    # so the notes reply failed with "Not found". Now it stores no state and edits nothing.
    ctx = _ctx()
    ctx.user_data["rec_creation_draft"] = {"token": "t" * 20}
    with patch("capitalguard.interfaces.telegram.conversation_handlers._creation_conversation_active", return_value=True):
        q, edit = _dispatch_add_notes(world, ctx)
    assert not [v for v in ctx.user_data.values() if isinstance(v, dict) and v.get("action") == "add_notes"]
    edit.assert_not_awaited()
    q.answer.assert_not_awaited()
    before = _snap(world.s)
    msg = MagicMock(); msg.text = "my note"; msg.reply_text = AsyncMock()
    with patch.object(mh, "get_service", return_value=_lifecycle(world.s)):
        asyncio.run(mh.PortfolioController.handle_text_input(SimpleNamespace(message=msg), ctx, world.s, world.a))
    world.s.flush()
    assert _snap(world.s) == before
    msg.reply_text.assert_not_awaited()


def test_add_notes_with_a_numeric_rec_id_still_reaches_the_management_edit_flow(world):
    # Guards the routing condition from widening: only a draft TOKEN is left to the creation conversation.
    from capitalguard.interfaces.telegram.keyboards import CallbackBuilder, CallbackNamespace
    ctx = _ctx()
    cb = CallbackBuilder.create(CallbackNamespace.RECOMMENDATION, "add_notes", 5)
    upd = SimpleNamespace(callback_query=_query(cb), effective_chat=SimpleNamespace(type="private"))
    with patch.object(mh, "get_service", return_value=_lifecycle(world.s)), \
         patch.object(mh.PortfolioController, "handle_edit_selection", new_callable=AsyncMock) as edit_sel:
        asyncio.run(mh.ActionRouter.dispatch(upd, ctx, world.s, world.a))
    edit_sel.assert_awaited_once()


def test_review_cancel_creation_with_a_live_draft_is_left_to_the_creation_conversation(world):
    # Live (test bot, after #625): Cancel Creation printed the cancel text, then the management router also took the click
    # (CANCEL_STRATEGY shares the "cancel" action) and added "Error: Not found". A numeric id still reaches management.
    ctx = _ctx()
    ctx.user_data["rec_creation_draft"] = {"token": "t" * 20}
    life = _lifecycle(world.s)
    upd = SimpleNamespace(callback_query=_query(_review_buttons()["❌ إلغاء الإنشاء"]), effective_chat=SimpleNamespace(type="private"))
    with patch.object(mh, "get_service", return_value=life), \
         patch.object(mh.PortfolioController, "handle_immediate_action", new_callable=AsyncMock) as imm:
        asyncio.run(mh.ActionRouter.dispatch(upd, ctx, world.s, world.a))
    imm.assert_not_awaited()
    from capitalguard.interfaces.telegram.keyboards import CallbackBuilder, CallbackNamespace
    upd2 = SimpleNamespace(callback_query=_query(CallbackBuilder.create(CallbackNamespace.RECOMMENDATION, "cancel", 5)), effective_chat=SimpleNamespace(type="private"))
    with patch.object(mh, "get_service", return_value=life), \
         patch.object(mh.PortfolioController, "handle_immediate_action", new_callable=AsyncMock) as imm2:
        asyncio.run(mh.ActionRouter.dispatch(upd2, ctx, world.s, world.a))
    imm2.assert_awaited_once()


def test_stale_review_add_notes_without_a_draft_says_the_preview_is_stale_and_stores_no_state(world):
    ctx = _ctx()
    q, edit = _dispatch_add_notes(world, ctx)
    assert not [v for v in ctx.user_data.values() if isinstance(v, dict) and v.get("action") == "add_notes"]
    edit.assert_not_awaited()
    q.answer.assert_awaited_once()
    assert q.answer.await_args.kwargs.get("show_alert") is True


def test_service_with_none_rec_id_raises_not_found_and_writes_nothing(world):
    life = _lifecycle(world.s)
    before = _snap(world.s)
    with pytest.raises(ValueError):
        asyncio.run(life.update_entry_and_notes_async(None, str(world.a.telegram_user_id), None, "x", world.s))
    assert _snap(world.s) == before


def test_service_owner_can_edit_own_notes(world):
    life = _lifecycle(world.s)
    asyncio.run(life.update_entry_and_notes_async(world.ra.id, str(world.a.telegram_user_id), None, "mine", world.s))
    assert world.s.get(Recommendation, world.ra.id).notes == "mine"


def test_foreign_user_cannot_edit_another_analysts_notes(world):
    life = _lifecycle(world.s)
    try:
        asyncio.run(life.update_entry_and_notes_async(world.rb.id, str(world.a.telegram_user_id), None, "hijack", world.s))
    except Exception:
        pass
    assert world.s.get(Recommendation, world.rb.id).notes == "orig"


def test_characterization_last_input_state_fallback_survives_without_awaiting_input(world):
    """handle_text_input falls back to context.user_data['last_input_state'] when no awaiting-input state exists.
    With the expiry candidate a FRESH stamped prompt applies; an expired or unstamped one does not (see test_management_input_expiry).
    The key is cleared after a successful save and on explicit cancel.
    Owner scope: the id comes from the user's own control panel. This documents current behavior; it is not asserted as desired."""
    ctx = _ctx()
    ctx.user_data["last_input_state"] = {"action": "edit_notes", "rec_id": world.ra.id, "chat_id": 1, "message_id": 2, "ts": __import__("time").time()}
    life = _lifecycle(world.s)
    msg = MagicMock(); msg.text = "stray text"; msg.reply_text = AsyncMock()
    with patch.object(mh, "get_service", return_value=life):
        asyncio.run(mh.PortfolioController.handle_text_input(SimpleNamespace(message=msg), ctx, world.s, world.a))
    # E four steps: staged only, wrong token no change, valid confirm once, repeat no second write
    assert world.s.get(Recommendation, world.ra.id).notes == "orig"
    assert "تأكيد تعديل" in msg.reply_text.await_args.args[0]
    state = ctx.user_data["last_input_state"]
    assert state["pending"]["value"] == "stray text"
    token = state["edit_token"]
    answers, edits = [], []
    async def answer(t=None, **k): answers.append(t)
    async def edit(t, **k): edits.append(t)
    def press(tok):
        q = SimpleNamespace(answer=answer, edit_message_text=edit, message=SimpleNamespace(chat_id=1, message_id=2))
        with patch.object(mh, "get_service", return_value=life):
            asyncio.run(mh.PortfolioController.handle_edit_confirm(
                SimpleNamespace(callback_query=q), ctx, world.s, world.a,
                TypedCallback.parse(f"mgmt:confirm_edit:{world.ra.id}:{tok}")))
    press("wrong-token")
    assert world.s.get(Recommendation, world.ra.id).notes == "orig"
    press(token)
    assert world.s.get(Recommendation, world.ra.id).notes == "stray text"
    assert "last_input_state" not in ctx.user_data
    press(token)  # repeat: no second write, stale refusal
    assert world.s.get(Recommendation, world.ra.id).notes == "stray text"
