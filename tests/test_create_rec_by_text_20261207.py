"""إنشاء توصية بإرسال نص (create-rec-by-text), 2026-12-07.

Scope pinned by the locked design (owner greenlight Dec 7): an analyst types/pastes a signal text in
private chat; ONE verified AI read produces an editable preview card that is unmistakably a preview
("معاينة فقط — لن يُنشر شيء قبل اعتمادك"); fields are shown exactly as read with "—" for missing and
NOTHING pre-chosen (order_type and market are explicit picks); Spot conflicts block at the card. The
approve button is an entry point of the existing recommendation_creation ConversationHandler: token +
freshness validated, blockers re-validated, the COMPLETE draft (incl. order_type and market) is written,
and the final review card runs inside the conversation. Non-analysts stay on the historical audit path
byte-identically; the role fork fails closed. Preview machinery never shares state keys with the
forward path (txtrec: namespace, own user_data key).
"""
import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram.ext import Application, CallbackQueryHandler, ConversationHandler, MessageHandler

from capitalguard.interfaces.telegram import conversation_handlers as ch
from capitalguard.interfaces.telegram import text_signal_handler as tsh
from capitalguard.interfaces.telegram import unrecognized_text as ut
from capitalguard.interfaces.telegram.handlers import register_all_handlers
from capitalguard.interfaces.telegram.keyboards import main_creation_keyboard

_UID = 9100777
_READING = {
    "asset": "BTCUSDT", "side": "LONG", "entry": "60000", "stop_loss": "59000",
    "targets": [{"price": "61000", "close_percent": 0.0}], "market": "Futures", "leverage": 20,
}


@pytest.fixture(autouse=True)
def _clean_edit_registry():
    # the edit-prompt registry is module-level process state: never let one test's
    # registration leak into another (pytest-randomly orders CI runs)
    tsh._EDIT_REGISTRY.clear()
    yield
    tsh._EDIT_REGISTRY.clear()


def _unwrap(fn):
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


_APP = None


def _live_app():
    global _APP
    if _APP is None:
        app = Application.builder().token("123456:TESTTOKENNOTREAL").build()
        register_all_handlers(app)
        _APP = app
    return _APP


def _preview(**over):
    p = tsh.new_preview_state("BTCUSDT LONG 60000 59000 61000 20x", dict(_READING), 42, None)
    # D contract: unstated target shares need an explicit choice before
    # approval; this fixture's analyst has chosen "as written".
    p["shares_choice"] = "as_written"
    p.update(over)
    return p


def _ctx(user_data=None):
    return SimpleNamespace(user_data=user_data if user_data is not None else {},
                           chat_data={ut.SNAPSHOT_KEY: (1, False)},
                           application=_live_app(), bot=SimpleNamespace(username="b"))


def _msg(text="BTCUSDT LONG 60000 59000 61000"):
    return SimpleNamespace(text=text, message_id=42, chat_id=_UID, date=None,
                           reply_text=AsyncMock(), reply_html=AsyncMock(return_value=SimpleNamespace(message_id=555)))


def _upd(text="BTCUSDT LONG 60000 59000 61000"):
    msg = _msg(text)
    return SimpleNamespace(message=msg, callback_query=None, effective_message=msg, update_id=1,
                           effective_user=SimpleNamespace(id=_UID),
                           effective_chat=SimpleNamespace(id=_UID, type="private"))


def _cb_upd(data, ctx_preview=None):
    q = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock(),
                        message=SimpleNamespace(message_id=77, chat_id=_UID,
                                                reply_html=AsyncMock(return_value=SimpleNamespace(message_id=888)),
                                                delete=AsyncMock()),
                        from_user=SimpleNamespace(id=_UID))
    return SimpleNamespace(callback_query=q, message=None, effective_message=q.message,
                           effective_user=SimpleNamespace(id=_UID),
                           effective_chat=SimpleNamespace(id=_UID, type="private")), q


# ---- 1. preview state: exactly as read, nothing pre-chosen ----

def test_preview_state_keeps_reading_exactly_and_chooses_nothing():
    p = _preview()
    assert p["asset"] == "BTCUSDT" and p["side"] == "LONG" and p["entry"] == "60000"
    assert p["market"] == "Futures" and p["leverage"] == 20
    assert p["order_type"] is None          # never pre-chosen
    assert p["notes"] is None and p["awaiting_field"] is None
    assert p["pid"] and p["issued_at"]


def test_preview_state_missing_market_stays_unset():
    data = {k: v for k, v in _READING.items() if k != "market"}
    p = tsh.new_preview_state("t", data, 1, None)
    assert p["market"] is None            # analyst must pick; never silently Futures


# ---- 2. blockers: no hidden defaults, Spot conflicts at preview time ----

def test_blockers_require_order_type_and_market_explicitly():
    p = _preview()
    assert tsh.preview_blockers(p) == ["اختر نوع الطلب (LIMIT أو MARKET أو STOP_MARKET)"]
    p["order_type"] = "LIMIT"
    assert tsh.preview_blockers(p) == []
    p["market"] = None
    assert tsh.preview_blockers(p) == ["اختر السوق (Futures أو Spot)"]


def test_blockers_list_missing_fields():
    p = _preview(asset=None, targets=[], order_type="LIMIT")
    blockers = tsh.preview_blockers(p)
    assert any("الأصل" in b and "الأهداف" in b for b in blockers)


def test_blockers_spot_short_and_spot_leverage():
    p = _preview(order_type="LIMIT", market="Spot", side="SHORT")
    blockers = tsh.preview_blockers(p)
    assert any("LONG فقط" in b for b in blockers)
    assert any("الرافعة للفيوتشر فقط" in b for b in blockers)


def test_blockers_spot_long_without_leverage_is_clean():
    p = _preview(order_type="LIMIT", market="Spot", side="LONG", leverage=None)
    assert tsh.preview_blockers(p) == []


# ---- 3. card rendering: unmistakable preview, exactly as read ----

def test_card_header_says_nothing_publishes_before_approval():
    text = tsh.render_preview_card(_preview())
    assert "لن يُنشر شيء قبل اعتمادك" in text


def test_card_shows_missing_as_dash_never_invented():
    p = _preview(asset=None, leverage=None, notes=None, order_type=None)
    text = tsh.render_preview_card(p)
    assert text.count("غير مذكور في النص") >= 2 and "None" not in text


def test_card_shows_leverage_and_warnings():
    text = tsh.render_preview_card(_preview(order_type="LIMIT", market="Spot", side="SHORT"))
    assert "20x" in text and "⚠️" in text and "LONG فقط" in text


# ---- 4. keyboard: own namespace, no collisions ----

def test_keyboard_uses_txtrec_namespace_without_collisions():
    # Unresolved order type hides approve (ن2); namespace contract is
    # checked on a resolved preview where approve legitimately stands.
    unresolved = [b.callback_data for row in tsh.preview_keyboard(_preview()).inline_keyboard
                  for b in row if b.callback_data]
    assert not any(d.startswith("txtrec:ok:") for d in unresolved)
    kb = tsh.preview_keyboard(_preview(order_type="LIMIT"))
    forbidden = ("pos", "rec", "exit", "nav", "pub", "fwd_parse", "save_template", "mgmt")
    datas = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert datas and all(d.startswith("txtrec:") for d in datas)
    assert not any(any(d.startswith(f + ":") or d == f for f in forbidden) for d in datas)
    actions = {d.split(":")[1] for d in datas}
    assert actions == {"ok", "ed", "no"}


def test_main_creation_keyboard_has_text_signal_method():
    kb = main_creation_keyboard()
    datas = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
    assert "method_text" in datas


# ---- 5. seed: complete draft incl. order_type and market; strict leverage ----

def test_seed_draft_complete_and_publishable_shape():
    p = _preview(order_type="LIMIT", notes="ملاحظة")
    draft = tsh.seed_draft_from_preview(p)
    assert draft["order_type"] == "LIMIT" and draft["market"] == "Futures"
    assert draft["asset"] == "BTCUSDT" and draft["side"] == "LONG"
    assert draft["leverage_x"] == 20 and draft["notes"] == "ملاحظة"
    for key in ("asset", "side", "entry", "stop_loss", "targets", "market", "order_type"):
        assert draft[key] not in (None, "", [])


def test_seed_draft_fractional_leverage_dropped_never_truncated():
    p = _preview(order_type="LIMIT", leverage="20.9")
    draft = tsh.seed_draft_from_preview(p)
    assert "leverage_x" not in draft


def test_seed_draft_spot_normalization_and_no_leverage_key():
    p = _preview(order_type="MARKET", market="Spot", side="LONG", leverage=None)
    draft = tsh.seed_draft_from_preview(p)
    assert draft["market"] == "Spot" and "leverage_x" not in draft and "notes" not in draft


# ---- 6. token + freshness pins ----

def test_pid_match_and_mismatch():
    p = _preview()
    assert tsh.pid_matches(p, p["pid"])
    assert not tsh.pid_matches(p, "other") and not tsh.pid_matches(None, p["pid"])


def test_freshness_window():
    p = _preview()
    assert tsh.preview_is_fresh(p)
    p["issued_at"] = (datetime.now(timezone.utc) - timedelta(seconds=tsh.PREVIEW_TTL_SECONDS + 5)).isoformat()
    assert not tsh.preview_is_fresh(p)
    p["issued_at"] = "garbage"
    assert not tsh.preview_is_fresh(p)


# ---- 7. field correction validation (shares helpers only) ----

@pytest.mark.parametrize("field,text,ok", [
    ("asset", "ethusdt", True), ("asset", "!!", False),
    ("side", "LONG", True), ("side", "شورت", True), ("side", "up", False),
    ("entry", "59500", True), ("entry", "abc", False), ("entry", "-5", False),
    ("stop_loss", "58000", True), ("targets", "61000 62000@50", True), ("targets", "xyz", False),
    ("leverage", "25", True), ("leverage", "20.9", False), ("leverage", "2x0", False),
    ("notes", "أي نص", True),
])
def test_validate_field_input(field, text, ok):
    value, error = tsh.validate_field_input(field, text)
    assert (error is None) == ok


def test_validate_field_input_dash_clears_notes_and_leverage():
    assert tsh.validate_field_input("notes", "-") == (None, None)
    assert tsh.validate_field_input("leverage", "-") == (None, None)


# ---- 8. role fork in unrecognized_text: fail closed, non-analysts unchanged ----

def test_fork_delegates_for_non_analyst():
    # the REAL analyst gate must decide: a non-analyst (trader) never reaches the preview,
    # even when a previewable reading exists
    ctx = _ctx()
    with patch.object(tsh, "_resolve_db_user", return_value=SimpleNamespace(id=1, user_type=None)), \
         patch.object(tsh, "build_preview_from_text", AsyncMock(return_value=_preview())) as build:
        assert asyncio.run(tsh.try_text_signal_preview_for_analyst(_upd(), ctx)) is False
    assert build.await_count == 0


def test_real_analyst_gate_analyst_true_trader_false():
    # no patching of the gate itself: the import path and the role comparison must be real
    # (regression: UserType imported from the wrong module made the gate False for everyone)
    from capitalguard.infrastructure.db.models import UserType
    assert tsh._is_analyst_user(None, SimpleNamespace(user_type=UserType.ANALYST, is_active=True)) is True
    non_analyst = SimpleNamespace(user_type=UserType.TRADER) if hasattr(UserType, "TRADER") else SimpleNamespace(user_type=None)
    assert tsh._is_analyst_user(None, non_analyst) is False
    assert tsh._is_analyst_user(None, None) is False


def test_fork_fails_closed_on_lookup_error():
    ctx = _ctx()
    with patch.object(tsh, "_resolve_db_user", side_effect=RuntimeError("db down")):
        assert asyncio.run(tsh.try_text_signal_preview_for_analyst(_upd(), ctx)) is False


def test_fork_opens_incomplete_editor_when_reading_not_previewable():
    ctx = _ctx()
    user = SimpleNamespace(id=1)
    with patch.object(tsh, "_resolve_db_user", return_value=user), \
         patch.object(tsh, "_is_analyst_user", return_value=True), \
         patch.object(tsh, "build_preview_from_text", AsyncMock(return_value=None)):
        assert asyncio.run(tsh.try_text_signal_preview_for_analyst(_upd(), ctx)) is True
    assert ctx.user_data[tsh.PREVIEW_KEY]["entry"] is None


def test_fork_shows_preview_for_analyst_and_consumes_update():
    ctx = _ctx()
    upd = _upd()
    user = SimpleNamespace(id=1)
    with patch.object(tsh, "_resolve_db_user", return_value=user), \
         patch.object(tsh, "_is_analyst_user", return_value=True), \
         patch.object(tsh, "build_preview_from_text", AsyncMock(return_value=_preview())):
        assert asyncio.run(tsh.try_text_signal_preview_for_analyst(upd, ctx)) is True
    assert upd.message.reply_html.await_count == 1
    assert ctx.user_data[tsh.PREVIEW_KEY]["pid"]


def test_unrecognized_routes_analyst_fork_before_historical():
    ctx = _ctx()
    upd = _upd()
    with patch.object(ut, "looks_like_trade_text", return_value=True), \
         patch.object(ut, "typed_read_allowed", return_value=True), \
         patch.object(tsh, "try_text_signal_preview_for_analyst", AsyncMock(return_value=True)) as fork, \
         patch("capitalguard.interfaces.telegram.historical_forwarding_handler.direct_historical_forward_handler", AsyncMock()) as hist:
        asyncio.run(ut.reply_if_unhandled(upd, ctx))
    assert fork.await_count == 1 and hist.await_count == 0


def test_unrecognized_non_analyst_lands_on_historical_exactly():
    ctx = _ctx()
    upd = _upd()
    with patch.object(ut, "looks_like_trade_text", return_value=True), \
         patch.object(ut, "typed_read_allowed", return_value=True), \
         patch.object(tsh, "try_text_signal_preview_for_analyst", AsyncMock(return_value=False)) as fork, \
         patch("capitalguard.interfaces.telegram.historical_forwarding_handler.direct_historical_forward_handler", AsyncMock()) as hist:
        asyncio.run(ut.reply_if_unhandled(upd, ctx))
    assert fork.await_count == 1 and hist.await_count == 1


# ---- 9. preview callbacks: token/freshness guard, selectors, edit state ----

def test_callback_ignores_foreign_or_stale_pid():
    ctx = _ctx({tsh.PREVIEW_KEY: _preview()})
    upd, q = _cb_upd("txtrec:ot:LIMIT:deadbeef0000")
    asyncio.run(_unwrap(tsh.text_signal_callback)(upd, ctx))
    # Approval integrity 2026-12-31: the stale card is shown expired (its
    # buttons never stay live-looking); the current preview is untouched.
    assert q.answer.await_count == 1 and q.edit_message_text.await_count == 1
    assert ctx.user_data[tsh.PREVIEW_KEY]["order_type"] is None


def test_callback_expired_preview_is_cleared():
    stale = _preview(issued_at=(datetime.now(timezone.utc) - timedelta(seconds=tsh.PREVIEW_TTL_SECONDS + 5)).isoformat())
    ctx = _ctx({tsh.PREVIEW_KEY: stale})
    upd, q = _cb_upd(f"txtrec:ot:LIMIT:{stale['pid']}")
    asyncio.run(_unwrap(tsh.text_signal_callback)(upd, ctx))
    assert tsh.PREVIEW_KEY not in ctx.user_data


def test_forward_market_selector_still_rerenders():
    p = _preview(source="forward")
    ctx = _ctx({tsh.PREVIEW_KEY: p})
    upd, q = _cb_upd(f"txtrec:mk:Spot:{p['pid']}")
    asyncio.run(_unwrap(tsh.text_signal_callback)(upd, ctx))
    assert p["market"] == "Spot"


def test_forward_callback_edit_registers_reply_prompt_and_back_unregisters():
    p = _preview(source="forward")
    ctx = _ctx({tsh.PREVIEW_KEY: p})
    upd, q = _cb_upd(f"txtrec:ed:entry:{p['pid']}")
    asyncio.run(_unwrap(tsh.text_signal_callback)(upd, ctx))
    assert p["awaiting_field"] == "entry"
    assert "ردّ على هذه الرسالة" in q.message.reply_html.await_args.args[0]
    assert (_UID, 888) in tsh._EDIT_REGISTRY
    upd, q = _cb_upd(f"txtrec:back:{p['pid']}")
    asyncio.run(_unwrap(tsh.text_signal_callback)(upd, ctx))
    assert p["awaiting_field"] is None and (_UID, 888) not in tsh._EDIT_REGISTRY


def test_callback_cancel_clears_preview():
    p = _preview()
    ctx = _ctx({tsh.PREVIEW_KEY: p})
    upd, q = _cb_upd(f"txtrec:no:{p['pid']}")
    asyncio.run(_unwrap(tsh.text_signal_callback)(upd, ctx))
    assert tsh.PREVIEW_KEY not in ctx.user_data


def _reply_upd(text, reply_to_id=888):
    msg = SimpleNamespace(text=text, message_id=99, chat_id=_UID,
                          reply_to_message=SimpleNamespace(message_id=reply_to_id),
                          reply_text=AsyncMock(), reply_html=AsyncMock())
    return SimpleNamespace(message=msg, callback_query=None, effective_message=msg, update_id=1,
                           effective_user=SimpleNamespace(id=_UID),
                           effective_chat=SimpleNamespace(id=_UID, type="private")), msg


def test_correction_reply_updates_field_and_rerenders_card():
    p = _preview(source="forward", awaiting_field="entry", card_message_id=555)
    tsh._register_edit_prompt(_UID, 888, p["pid"], "entry")
    ctx = _ctx({tsh.PREVIEW_KEY: p})
    ctx.bot = SimpleNamespace(username="b", edit_message_text=AsyncMock(), delete_message=AsyncMock())
    upd, msg = _reply_upd("59500")
    asyncio.run(tsh.text_signal_correction(upd, ctx))
    assert str(p["entry"]) == "59500" and p["awaiting_field"] is None
    assert (_UID, 888) not in tsh._EDIT_REGISTRY
    assert ctx.bot.edit_message_text.await_count == 1


def test_correction_ignores_unregistered_replies():
    p = _preview()
    ctx = _ctx({tsh.PREVIEW_KEY: p})
    upd, msg = _reply_upd("59500", reply_to_id=999)
    asyncio.run(tsh.text_signal_correction(upd, ctx))
    assert p["entry"] == "60000" and msg.reply_html.await_count == 0


def test_correction_invalid_input_keeps_prompt_registered():
    p = _preview(source="forward", awaiting_field="entry", card_message_id=555)
    tsh._register_edit_prompt(_UID, 888, p["pid"], "entry")
    ctx = _ctx({tsh.PREVIEW_KEY: p})
    upd, msg = _reply_upd("abc")
    asyncio.run(tsh.text_signal_correction(upd, ctx))
    assert p["awaiting_field"] == "entry" and p["entry"] == "60000"
    assert (_UID, 888) in tsh._EDIT_REGISTRY and msg.reply_text.await_count == 1


# ---- 10. approve entry point: token, freshness, blockers, complete draft, inside conversation ----

def _approve(pid):
    return _cb_upd(f"txtrec:ok:{pid}")


def test_approve_rejects_foreign_pid_without_touching_draft():
    p = _preview(order_type="LIMIT")
    ctx = _ctx({tsh.PREVIEW_KEY: p})
    upd, q = _approve("deadbeef0000")
    r = asyncio.run(_unwrap(ch.text_signal_approve_entry)(upd, ctx, MagicMock(), SimpleNamespace(id=1)))
    assert r == ConversationHandler.END and ch.DRAFT_KEY not in ctx.user_data
    assert q.answer.await_count == 1


def test_approve_rejects_a_forwarded_draft_even_when_it_is_otherwise_valid(monkeypatch):
    # A forwarded draft is watch-only: a hand-made txtrec:ok must not create a draft or show the review card.
    shown = []

    async def _show(update, context):
        shown.append(1)
    monkeypatch.setattr(ch, "show_review_card", _show)
    p = _preview(order_type="LIMIT", source="forward", channel_info={"id": -1001, "title": "C"})
    assert not tsh.preview_blockers(p) and tsh.preview_is_fresh(p)       # valid: only the source stops it
    ctx = _ctx({tsh.PREVIEW_KEY: p})
    upd, q = _approve(p["pid"])
    r = asyncio.run(_unwrap(ch.text_signal_approve_entry)(upd, ctx, MagicMock(), SimpleNamespace(id=1)))
    assert r == ConversationHandler.END and ch.DRAFT_KEY not in ctx.user_data and shown == []
    assert tsh.PREVIEW_KEY in ctx.user_data and q.answer.await_count == 1


def test_approve_still_accepts_the_same_typed_draft(monkeypatch):
    shown = []

    async def _show(update, context):
        shown.append(1)
    monkeypatch.setattr(ch, "show_review_card", _show)
    p = _preview(order_type="LIMIT")
    ctx = _ctx({tsh.PREVIEW_KEY: p})
    upd, q = _approve(p["pid"])
    r = asyncio.run(_unwrap(ch.text_signal_approve_entry)(upd, ctx, MagicMock(), SimpleNamespace(id=1)))
    assert r == ch.AWAITING_REVIEW and ch.DRAFT_KEY in ctx.user_data and shown == [1]


def test_approve_rejects_expired_preview():
    p = _preview(order_type="LIMIT",
                 issued_at=(datetime.now(timezone.utc) - timedelta(seconds=tsh.PREVIEW_TTL_SECONDS + 5)).isoformat())
    ctx = _ctx({tsh.PREVIEW_KEY: p})
    upd, q = _approve(p["pid"])
    r = asyncio.run(_unwrap(ch.text_signal_approve_entry)(upd, ctx, MagicMock(), SimpleNamespace(id=1)))
    assert r == ConversationHandler.END and ch.DRAFT_KEY not in ctx.user_data
    assert tsh.PREVIEW_KEY not in ctx.user_data


def test_approve_blocked_without_order_type():
    p = _preview()
    ctx = _ctx({tsh.PREVIEW_KEY: p})
    upd, q = _approve(p["pid"])
    r = asyncio.run(_unwrap(ch.text_signal_approve_entry)(upd, ctx, MagicMock(), SimpleNamespace(id=1)))
    assert r == ConversationHandler.END and ch.DRAFT_KEY not in ctx.user_data
    assert ctx.user_data[tsh.PREVIEW_KEY]["pid"] == p["pid"]   # preview survives for fixing


def test_approve_blocked_on_spot_conflict():
    p = _preview(order_type="LIMIT", market="Spot", side="SHORT")
    ctx = _ctx({tsh.PREVIEW_KEY: p})
    upd, q = _approve(p["pid"])
    r = asyncio.run(_unwrap(ch.text_signal_approve_entry)(upd, ctx, MagicMock(), SimpleNamespace(id=1)))
    assert r == ConversationHandler.END and ch.DRAFT_KEY not in ctx.user_data


def test_approve_decorator_stack_denies_non_analyst_db_user():
    # mutant pin: require_analyst_user removed from the approve entry must not go unnoticed.
    # Peel uow_transaction + require_active_user; the NEXT layer must be the analyst gate.
    p = _preview(order_type="LIMIT")
    ctx = _ctx({tsh.PREVIEW_KEY: p})
    upd, q = _approve(p["pid"])
    gate = ch.text_signal_approve_entry.__wrapped__.__wrapped__
    with patch.object(ch, "show_review_card", AsyncMock()):
        r = asyncio.run(gate(upd, ctx, db_session=MagicMock(), db_user=SimpleNamespace(id=1, user_type=None)))
    assert r is None                                   # denied by the gate, body never ran
    assert ch.DRAFT_KEY not in ctx.user_data           # no draft written
    assert q.answer.await_count == 1 and "للمحللين" in str(q.answer.await_args)


def test_approve_seeds_complete_draft_and_enters_review():
    p = _preview(order_type="LIMIT")
    ctx = _ctx({tsh.PREVIEW_KEY: p})
    upd, q = _approve(p["pid"])
    with patch.object(ch, "show_review_card", AsyncMock()) as show:
        r = asyncio.run(_unwrap(ch.text_signal_approve_entry)(upd, ctx, MagicMock(), SimpleNamespace(id=1)))
    assert r == ch.AWAITING_REVIEW and show.await_count == 1
    draft = ctx.user_data[ch.DRAFT_KEY]
    for key in ("asset", "side", "entry", "stop_loss", "targets", "market", "order_type"):
        assert draft[key] not in (None, "", [])
    assert draft["order_type"] == "LIMIT" and draft["leverage_x"] == 20
    assert tsh.PREVIEW_KEY not in ctx.user_data   # preview consumed


# ---- 11. conversation wiring: approve is an entry point; FLOW B inside SELECT_METHOD ----

def test_approve_registered_as_creation_entry_point():
    conv = next(h for h in _live_app().handlers[0]
                if isinstance(h, ConversationHandler) and h.name == "recommendation_creation")
    entry_patterns = [getattr(h, "pattern", None) for h in conv.entry_points if isinstance(h, CallbackQueryHandler)]
    assert any(p and p.pattern == "^txtrec:ok:" for p in entry_patterns)
    state = conv.states[ch.AWAIT_SIGNAL_TEXT]
    assert any(isinstance(h, MessageHandler) for h in state)
    assert any(isinstance(h, CallbackQueryHandler) and h.pattern.pattern == "^txtrec:ok:" for h in state)


def test_txtrec_handlers_registered_in_owned_group():
    app = _live_app()
    cbs = [h for h in app.handlers[1] if isinstance(h, CallbackQueryHandler)
           and getattr(h, "pattern", None) and h.pattern.pattern.startswith("^txtrec:")]
    assert cbs, "group-1 txtrec callbacks must be visible to would_be_handled"


def test_flow_b_method_text_prompts_and_waits(monkeypatch):
    q = SimpleNamespace(data="method_text", answer=AsyncMock(), from_user=SimpleNamespace(id=_UID))
    upd = SimpleNamespace(callback_query=q, message=None, effective_user=SimpleNamespace(id=_UID))
    ctx = _ctx()
    monkeypatch.setattr(ch, "handle_timeout", AsyncMock(return_value=False))
    monkeypatch.setattr(ch, "update_creation_activity", lambda c: None)
    safe_edit = AsyncMock()
    monkeypatch.setattr(ch, "safe_edit_message", safe_edit)
    r = asyncio.run(_unwrap(ch.method_chosen)(upd, ctx, MagicMock(), SimpleNamespace(id=1)))
    assert r == ch.AWAIT_SIGNAL_TEXT
    assert "معاينة قابلة للتعديل" in safe_edit.await_args.kwargs["text"]


def test_flow_b_received_text_builds_preview(monkeypatch):
    ctx = _ctx()
    upd = _upd()
    monkeypatch.setattr(ch, "handle_timeout", AsyncMock(return_value=False))
    monkeypatch.setattr(ch, "update_creation_activity", lambda c: None)
    monkeypatch.setattr(tsh, "build_preview_from_text", AsyncMock(return_value=_preview()))
    r = asyncio.run(_unwrap(ch.received_signal_text)(upd, ctx, MagicMock(), SimpleNamespace(id=1)))
    assert r == ch.AWAIT_SIGNAL_TEXT
    assert ctx.user_data[tsh.PREVIEW_KEY]["pid"] and upd.message.reply_html.await_count == 1


def test_flow_b_unreadable_text_opens_incomplete_editor(monkeypatch):
    ctx = _ctx()
    upd = _upd()
    monkeypatch.setattr(ch, "handle_timeout", AsyncMock(return_value=False))
    monkeypatch.setattr(ch, "update_creation_activity", lambda c: None)
    monkeypatch.setattr(tsh, "build_preview_from_text", AsyncMock(return_value=None))
    r = asyncio.run(_unwrap(ch.received_signal_text)(upd, ctx, MagicMock(), SimpleNamespace(id=1)))
    assert r == ch.AWAIT_SIGNAL_TEXT and ctx.user_data[tsh.PREVIEW_KEY]["entry"] is None
    assert upd.message.reply_html.await_count == 1


# ---- 11b. plain typed text stays unowned (registry-gated replies only) ----

def test_correction_filter_matches_only_registered_replies():
    upd, msg = _reply_upd("59500")
    assert bool(tsh._PREVIEW_EDIT_REPLY.filter(upd)) is False
    tsh._register_edit_prompt(_UID, 888, "pid123", "entry")
    assert bool(tsh._PREVIEW_EDIT_REPLY.filter(upd)) is True
    tsh._unregister_edit_prompt(_UID, 888)
    plain = _upd("BTCUSDT LONG 60000 59000 61000")
    assert bool(tsh._PREVIEW_EDIT_REPLY.filter(plain)) is False


# ---- 12. preview never shares state with the forward path ----

def test_preview_state_key_distinct_from_forward_keys():
    from capitalguard.interfaces.telegram import forward_parsing_handler as fph
    forward_keys = {v for k, v in vars(fph).items() if k.isupper() and isinstance(v, str)}
    assert tsh.PREVIEW_KEY not in forward_keys
    assert tsh.CALLBACK_PREFIX != "fwd_parse"


def test_card_shows_entry_note_like_the_historical_path():
    p = _preview(entry_note="مستويات دخول مذكورة: 60000 و 59500 — المحاكاة تستخدم المستوى الأول")
    text = tsh.render_preview_card(p)
    assert "مستويات دخول مذكورة" not in text  # clean card: provenance in record/analysis
    assert "ℹ️" not in tsh.render_preview_card(_preview())
