"""Preview-button clarity batch (2027-01-01, reviewer 20037 follow-up).

Diagnosis (preview-buttons-controlled-20270101.md): the stage advance
«اعتماد واختيار القنوات» -> «اعتماد ونشر» is designed, not a spontaneous
swap, but two clarity/robustness defects stood:

1. The first-stage label promised channel selection, while the next face
   is the final review with default channels already declared and manual
   channel choice optional afterwards. The button and card text now name
   what actually follows; stages and the shares contract are unchanged.
2. A duplicate/queued press of the first button after the advance
   (retired pid) expired the pressed card and ended the conversation.
   The review card is that same message edited in place, so the stale
   press wiped the live review face. It is now refused with an Arabic
   alert only — no edit, no state change, nothing created or published —
   while a truly stale card with nothing live still expires as before.
3. Reviewer 20062: that promised declaration reached only the fixed
   (LIMIT) review face; the MARKET review face now declares its default
   channels (or their absence) from its own signed preview too.
"""
import asyncio
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

from telegram.ext import ConversationHandler

from capitalguard.interfaces.telegram import conversation_handlers as ch
from capitalguard.interfaces.telegram import text_signal_handler as tsh

_UID = 9100779
_TARGETS = [{"price": Decimal("50400"), "close_percent": 50.0},
            {"price": Decimal("51700"), "close_percent": 50.0}]


def _unwrap(fn):
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _preview(**overrides):
    data = {"asset": "BTCUSDT", "side": "LONG", "entry": Decimal("49250"),
            "stop_loss": Decimal("47750"), "targets": list(_TARGETS),
            "market": "Futures"}
    card_message_id = overrides.pop("card_message_id", None)
    data.update(overrides)
    preview = tsh.new_preview_state("BTCUSDT LONG", data, 7, None)
    preview["order_type"] = "LIMIT"
    if card_message_id is not None:
        preview["card_message_id"] = card_message_id
    return preview


def _stale_press(user_data, pid="retired-pid", message_id=77):
    query = NS(data=f"txtrec:ok:{pid}", answer=AsyncMock(),
               edit_message_text=AsyncMock(),
               edit_message_reply_markup=AsyncMock(),
               message=NS(message_id=message_id, chat_id=_UID,
                          chat=NS(type="private")),
               from_user=NS(id=_UID))
    update = NS(callback_query=query, message=None,
                effective_message=query.message,
                effective_user=NS(id=_UID),
                effective_chat=NS(id=_UID, type="private"))
    ctx = NS(user_data=user_data, bot_data={},
             bot=NS(username="b", edit_message_text=AsyncMock(),
                    edit_message_reply_markup=AsyncMock()))
    result = asyncio.run(_unwrap(ch.text_signal_approve_entry)(
        update, ctx, MagicMock(), NS(id=1)))
    return result, query, ctx


# --- 1: the first stage names what actually follows -------------------------

def test_approve_button_names_final_review_not_channel_selection():
    preview = _preview()
    assert tsh.preview_blockers(preview) == []
    buttons = [b.text for row in tsh.preview_keyboard(preview).inline_keyboard
               for b in row]
    assert "✅ اعتماد ومراجعة النشر" in buttons
    assert not any("اعتماد واختيار القنوات" in text for text in buttons)


def test_preview_card_text_declares_default_channels_and_optional_choice():
    card = tsh.render_preview_card(_preview())
    assert "يفتح المراجعة النهائية" in card
    assert "قنوات افتراضية معلنة" in card
    assert "اختيار القنوات يدوياً اختياري" in card
    assert "«اعتماد ونشر»" in card
    assert "يفتح اختيار القنوات" not in card


# --- 2: a retired-pid duplicate press never wipes the live face -------------

def test_duplicate_press_after_advance_alerts_only_and_keeps_review():
    # The state after the first press: preview cleared, signed review
    # draft live on the same message the stale button belongs to.
    draft = {"asset": "BTCUSDT", "token": "signed-review-token",
             "target_channel_ids": {123}}
    result, query, ctx = _stale_press({ch.DRAFT_KEY: draft})
    # None keeps the current conversation state (AWAITING_REVIEW) —
    # the conversation is not ended and its signed token is not stranded.
    assert result is None
    query.answer.assert_awaited_once()
    alert = query.answer.await_args.args[0]
    assert "لم تعد صالحة" in alert and "لم يُنشأ أو يُنشر شيء" in alert
    assert query.answer.await_args.kwargs.get("show_alert") is True
    # The live review face is not edited or stripped.
    query.edit_message_text.assert_not_awaited()
    query.edit_message_reply_markup.assert_not_awaited()
    # Nothing created, published, or mutated.
    assert ctx.user_data == {ch.DRAFT_KEY: draft}


def test_stale_press_on_live_preview_face_alerts_only():
    # Same message re-rendered under a rotated pid: the queued old press
    # must not expire the current preview face it lands on.
    preview = _preview(card_message_id=77)
    result, query, ctx = _stale_press({tsh.PREVIEW_KEY: preview},
                                      message_id=77)
    assert result is None
    query.answer.assert_awaited_once()
    query.edit_message_text.assert_not_awaited()
    query.edit_message_reply_markup.assert_not_awaited()
    assert tsh.get_preview(ctx) is preview


def test_superseded_card_beside_live_preview_still_expires_and_ends():
    # The established approval-binding contract stands for a superseded
    # card beside a newer preview: only the live review/preview face on
    # the pressed message itself is protected from expiry above.
    preview = _preview(card_message_id=99)
    result, query, ctx = _stale_press({tsh.PREVIEW_KEY: preview},
                                      message_id=77)
    assert result == ConversationHandler.END
    query.edit_message_text.assert_awaited_once()
    assert tsh.get_preview(ctx) is preview


def test_truly_stale_card_with_nothing_live_still_expires_and_ends():
    result, query, ctx = _stale_press({})
    assert result == ConversationHandler.END
    query.answer.assert_awaited_once()
    assert "لم تعد صالحة" in query.answer.await_args.args[0]
    query.edit_message_text.assert_awaited_once()
    assert ctx.user_data == {}


# --- 3: the MARKET review face itself declares the default channels --------
# Reviewer 20062 on 01ffa4dc: the preview card promises default channels
# declared on the review face, but show_review_card appended the channel
# names/declaration only for a fixed (LIMIT) review; a MARKET draft stages
# _MARKET_REVIEW_KEY, so its review face named no channels at all. These
# drive the real MARKET show_review_card face, not LIMIT.

def _market_review_face(monkeypatch, db_session, actor_id, with_channel):
    from contextlib import nullcontext
    from datetime import datetime, timezone

    from capitalguard.config import settings
    from capitalguard.domain.entities import UserType as UserTypeEntity
    from capitalguard.infrastructure.db.repository import UserRepository
    from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
    from tests.test_webapp_analyst_preview_confirm import (
        _analyst_and_channel, _creation_service)

    channel = None
    if with_channel:
        _, channel = _analyst_and_channel(db_session, actor_id)
    else:
        UserRepository(db_session).find_or_create(
            telegram_id=actor_id, first_name="Preview Analyst",
            user_type=UserTypeEntity.ANALYST, is_active=True)
        db_session.flush()
    monkeypatch.setattr(settings, "API_KEY", "fixture-preview-key")
    service = _creation_service(with_outbox=True)
    service.alert_service = NS(observed_card_quote=lambda asset, market:
        CardObservedQuote(asset, market, "BINANCE_WS", Decimal("49250"),
                          datetime.now(timezone.utc)))
    monkeypatch.setattr(ch, "independent_read_session",
                        lambda: nullcontext(db_session))
    monkeypatch.setattr(ch, "get_service",
                        lambda _, name, _type: service
                        if name == "creation_service" else service.price_service)
    draft = {"asset": "BTCUSDT", "market": "Futures", "side": "LONG",
             "order_type": "MARKET", "stop_loss": Decimal("47750"),
             "targets": list(_TARGETS), "notes": ""}
    message = NS(reply_text=AsyncMock(), reply_html=AsyncMock())
    update = NS(effective_user=NS(id=actor_id, is_bot=False),
                effective_message=message, message=message,
                callback_query=None)
    context = NS(user_data={ch.DRAFT_KEY: draft})
    state = asyncio.run(ch.show_review_card(update, context))
    return state, draft, message, channel


def test_market_review_face_declares_default_channels(monkeypatch, db_session):
    state, draft, message, channel = _market_review_face(
        monkeypatch, db_session, 9100780, with_channel=True)
    assert state == ch.AWAITING_REVIEW
    # The MARKET path staged its own signed review, not a fixed review.
    assert ch._MARKET_REVIEW_KEY in draft
    assert ch._FIXED_REVIEW_KEY not in draft
    assert draft["target_channel_ids"] == {channel.telegram_channel_id}
    message.reply_html.assert_awaited_once()
    rendered = message.reply_html.await_args.args[0]
    assert f"📢 قنوات النشر المختارة: {channel.title}" in rendered
    assert "الافتراضي المعلن: كل قنواتك المفعّلة" in rendered


def test_market_review_face_declares_no_channels(monkeypatch, db_session):
    state, draft, message, _ = _market_review_face(
        monkeypatch, db_session, 9100781, with_channel=False)
    assert state == ch.AWAITING_REVIEW
    assert ch._MARKET_REVIEW_KEY in draft
    assert draft["target_channel_ids"] == set()
    message.reply_html.assert_awaited_once()
    rendered = message.reply_html.await_args.args[0]
    assert "📢 لا قنوات مرتبطة مفعّلة بحسابك" in rendered
