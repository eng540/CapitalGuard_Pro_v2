"""Creation-track closure (2027-01-01): stuck MARKET session, small-asset
quote freshness, edit-button labelling.

Proven diagnosis (code, not hypothesis):
1. ``_renew_market_review`` answered a correct slippage refusal by editing
   the card to bare text and returning AWAITING_PRICES, so later lines were
   swallowed by the prices state until /newrec. Renewal must re-issue a
   signed preview at a live price with the preserved values for a fresh
   explicit approval, or end guided with the draft saved/resumable.
2. Freshness: the documented-quote age bound is 10s (CARD_QUOTE_MAX_AGE),
   WS first then timed REST of the same venue; a degraded/unsubscribed
   symbol's WS quote is dropped, leaving REST. Two code defects made that
   path refuse longer than the bound requires: (a) a WS quote with any
   remaining life (e.g. ~3s, as witnessed) was returned without trying the
   fresher REST print, so the preview was born near expiry; (b) the timed
   REST cache lived 10s from FETCH time, not from the venue timestamp, and
   a transient REST failure was negative-cached for the whole 10s window,
   so retries kept serving an expired quote / a poisoned miss. The 10s
   guard itself is unchanged; no price is invented.
3. The non-text edit button is a WebApp page, not a chat prompt; it is now
   labelled as such beside the immediate text path.
4. Reviewer 20279/20281: the renewed preview's actual keyboard was never
   asserted (show_review_card was mocked) — with channels it must carry
   the real «اعتماد ونشر» publish action for the new signed token, and
   with none the card must declare that reason and offer link/save with
   no publish action. And a failed renewal saved the draft through
   save_draft, whose whitelist dropped target_channel_ids while
   clean_creation_state dropped the picker selection, so a custom
   audience silently widened to every active channel on resume.
5. Reviewer 20308: a preserved channel can deactivate/unlink between save
   and resume. Reinstalling it only re-refused in the bare prices state
   (the text promised a reselection that did not exist), and renewal
   saved the dead ids again, looping the failure. The refusal now opens
   the real picker from that point: dead ids are removed declared by
   name (never replaced, never widened), the still-active remainder
   stays selected, values stay intact, and no later save can persist
   the invalid ids.
6. Reviewer 20324/20326: unlinking/deleting removes the Channel link row,
   so list_by_analyst no longer carries the dead channel's name at all —
   it is now declared by name from the surviving ChannelCatalog identity
   without being listed as selectable again. And a channel that dies
   between the signed review and the publish press is refused at publish
   time into the same reselection, with nothing created.
"""
import asyncio
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from telegram.ext import ConversationHandler

from capitalguard.application.services import price_service as ps
from capitalguard.application.services.web_command_service import WebMarketReviewChanged
from capitalguard.application.services.web_venue_quote import resolve_web_venue_quote
from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
from capitalguard.interfaces.telegram import conversation_handlers as ch
from capitalguard.interfaces.telegram import text_signal_handler as tsh

_UID = 9100779
_SLIPPAGE_REFUSAL = (
    "لم تُنشأ توصية: سعر المعاينة 100، السعر الحالي 100.105، "
    "الانزلاق المسموح 0.10%. السعر خارج النطاق. اطلب معاينة جديدة.")


def _draft():
    return {"asset": "PEPEUSDT", "market": "Futures", "side": "LONG",
            "order_type": "MARKET", "entry": Decimal("100"),
            "stop_loss": Decimal("95"),
            "targets": [{"price": Decimal("110"), "close_percent": 100}],
            "market_slippage_pct": "0.10", "token": "old-token",
            ch._MARKET_REVIEW_KEY: {"revision": "old-token"},
            "target_channel_ids": {-1001}}


def _renew_ctx(monkeypatch, show_result):
    draft = _draft()
    ctx = NS(user_data={ch.DRAFT_KEY: draft}, bot_data={})
    query = NS(edit_message_text=AsyncMock(),
               message=NS(message_id=77, chat_id=_UID,
                          reply_text=AsyncMock(), reply_html=AsyncMock()))
    update = NS(callback_query=query, effective_user=NS(id=_UID),
                effective_message=query.message)
    seen = {}

    async def show(_update, _ctx):
        seen.update(token=draft.get("token"),
                    review=draft.get(ch._MARKET_REVIEW_KEY),
                    entry=draft.get("entry"))
        return show_result

    monkeypatch.setattr(ch, "show_review_card", show)
    return update, ctx, draft, query, seen


def test_slippage_refusal_renews_signed_preview_with_preserved_values(monkeypatch):
    update, ctx, draft, query, seen = _renew_ctx(monkeypatch, ch.AWAITING_REVIEW)
    result = asyncio.run(ch._renew_market_review(
        update, ctx, WebMarketReviewChanged(_SLIPPAGE_REFUSAL)))
    # Fresh explicit approval on a renewed preview, never the bare prices state.
    assert result == ch.AWAITING_REVIEW
    assert seen == {"token": None, "review": None, "entry": None}  # old signing retired first
    assert draft["stop_loss"] == Decimal("95")
    assert draft["targets"][0]["price"] == Decimal("110")
    assert draft["market_slippage_pct"] == "0.10"
    notice = query.message.reply_text.await_args.args[0]
    assert "100.105" in notice and "معاينة جديدة" in notice
    assert "اعتماد" in notice  # the previous approval was not executed


def test_failed_renewal_ends_guided_with_saved_resumable_draft(monkeypatch):
    update, ctx, draft, query, _seen = _renew_ctx(monkeypatch, ch.AWAITING_PRICES)
    result = asyncio.run(ch._renew_market_review(
        update, ctx, WebMarketReviewChanged(_SLIPPAGE_REFUSAL)))
    assert result == ConversationHandler.END  # no state left swallowing lines
    assert ch.DRAFT_KEY not in ctx.user_data
    saved = ctx.user_data[tsh.SAVED_DRAFT_KEY]
    assert saved["asset"] == "PEPEUSDT" and str(saved["stop_loss"]) == "95"
    assert saved["order_type"] == "MARKET"
    assert saved["target_channel_ids"] == [-1001]  # chosen audience survives the save
    edit = query.edit_message_text.await_args
    assert "مسودتك محفوظة" in edit.kwargs["text"]
    callbacks = [b.callback_data for row in edit.kwargs["reply_markup"].inline_keyboard
                 for b in row]
    assert callbacks == ["txtrec:resume:saved"]


def _quote(source, age_seconds, price="100"):
    return CardObservedQuote("PEPEUSDT", "Futures", source, Decimal(price),
                             datetime.now(timezone.utc) - timedelta(seconds=age_seconds))


def test_near_expiry_ws_quote_tries_fresher_rest_print():
    ws = _quote("BINANCE_WS", 7)  # ~3s of life left, as witnessed live
    rest = _quote("BINANCE_REST", 0, "100.05")
    read = AsyncMock(return_value=rest)
    quote, remaining = asyncio.run(resolve_web_venue_quote(
        NS(get_timed_futures_quote=read),
        NS(observed_card_quote=Mock(return_value=ws)),
        "PEPEUSDT", "Futures", cached_only=False))
    assert quote is rest and remaining > 9000
    read.assert_awaited_once_with("PEPEUSDT")


def test_near_expiry_ws_quote_kept_when_rest_unavailable():
    ws = _quote("BINANCE_WS", 7)
    read = AsyncMock(return_value=None)
    quote, remaining = asyncio.run(resolve_web_venue_quote(
        NS(get_timed_futures_quote=read),
        NS(observed_card_quote=Mock(return_value=ws)),
        "PEPEUSDT", "Futures", cached_only=False))
    assert quote is ws and 0 < remaining <= 3000


def test_fresh_ws_quote_still_never_calls_rest():
    ws = _quote("BINANCE_WS", 1)
    read = AsyncMock(return_value=_quote("BINANCE_REST", 0))
    quote, remaining = asyncio.run(resolve_web_venue_quote(
        NS(get_timed_futures_quote=read),
        NS(observed_card_quote=Mock(return_value=ws)),
        "PEPEUSDT", "Futures", cached_only=False))
    assert quote is ws and remaining > 8000
    read.assert_not_awaited()


def test_cached_only_reader_never_fetches_rest_for_near_expiry_ws():
    ws = _quote("BINANCE_WS", 7)
    read = AsyncMock(return_value=_quote("BINANCE_REST", 0))
    quote, _remaining = asyncio.run(resolve_web_venue_quote(
        NS(get_timed_futures_quote=read),
        NS(observed_card_quote=Mock(return_value=ws)),
        "PEPEUSDT", "Futures", cached_only=True))
    assert quote is ws
    read.assert_not_awaited()


@pytest.fixture
def _timed_cache():
    key = "price:venue-observed:futures:PEPEUSDT"
    ps.price_cache.delete(key)
    yield key
    ps.price_cache.delete(key)


def test_timed_rest_cache_expires_with_venue_timestamp_not_fetch(monkeypatch, _timed_cache):
    stale = _quote("BINANCE_REST", 11)   # already past the 10s bound at fetch
    fresh = _quote("BINANCE_REST", 0, "100.05")
    fetch = AsyncMock(side_effect=[stale, fresh])
    monkeypatch.setattr(ps.BinancePricing, "get_timed_futures_price", fetch)
    svc = ps.PriceService()
    assert asyncio.run(svc.get_timed_futures_quote("PEPEUSDT")) is stale
    # The expired print is not re-served from cache; re-fetching the same
    # stale print is bounded briefly, then the next attempt fetches fresh.
    assert asyncio.run(svc.get_timed_futures_quote("PEPEUSDT")) is None
    value, _expiry = ps.price_cache._cache[_timed_cache]
    ps.price_cache._cache[_timed_cache] = (value, time.time() - 1)
    assert asyncio.run(svc.get_timed_futures_quote("PEPEUSDT")) is fresh
    assert fetch.await_count == 2


def test_timed_rest_cache_ttl_is_remaining_freshness(monkeypatch, _timed_cache):
    quote = _quote("BINANCE_REST", 7)  # 3s of documented life left
    monkeypatch.setattr(ps.BinancePricing, "get_timed_futures_price",
                        AsyncMock(return_value=quote))
    assert asyncio.run(ps.PriceService().get_timed_futures_quote("PEPEUSDT")) is quote
    _value, expiry = ps.price_cache._cache[_timed_cache]
    assert 0 < expiry - time.time() <= 3.5


def test_timed_rest_failure_is_not_negative_cached_for_full_window(monkeypatch, _timed_cache):
    monkeypatch.setattr(ps.BinancePricing, "get_timed_futures_price",
                        AsyncMock(return_value=None))
    assert asyncio.run(ps.PriceService().get_timed_futures_quote("PEPEUSDT")) is None
    _value, expiry = ps.price_cache._cache[_timed_cache]
    assert 0 < expiry - time.time() <= 1.5  # bounded retry, not a poisoned 10s


def test_web_edit_button_names_its_page_beside_text_path(monkeypatch):
    preview = tsh.new_preview_state(
        "PEPEUSDT MARKET", {"asset": "PEPEUSDT", "side": "LONG", "entry": None,
                            "stop_loss": "95", "market": "Futures",
                            "targets": [{"price": "110", "close_percent": 100}]},
        42, None)
    preview.update(order_type="MARKET", shares_choice="as_written", form_actor=_UID)
    monkeypatch.setattr(tsh, "_preview_form_url",
                        lambda _p: "https://example.invalid/preview/values?draft=x")
    buttons = [b for row in tsh.preview_keyboard(preview).inline_keyboard for b in row]
    web = [b for b in buttons if b.web_app is not None]
    assert len(web) == 1 and "صفحة Web" in web[0].text
    assert any("تعديل القيم نصياً" in b.text for b in buttons)
    assert any((b.callback_data or "").startswith("txtrec:ok:") for b in buttons)


# --- 4: reviewer 20279/20281 — renewed keyboard + preserved audience ------

def _renewed_face(monkeypatch, db_session, actor_id, *, channels=1,
                  picker=None, draft_channels=None):
    """Drive the REAL _renew_market_review -> show_review_card face.

    channels: active linked channels to create (0 = none). picker /
    draft_channels: a custom selection to stage, or None for default."""
    from contextlib import nullcontext

    from capitalguard.config import settings
    from capitalguard.domain.entities import UserType as UserTypeEntity
    from capitalguard.infrastructure.db.models import Channel
    from capitalguard.infrastructure.db.repository import UserRepository
    from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
    from tests.test_webapp_analyst_preview_confirm import (
        _analyst_and_channel, _creation_service)

    created = []
    if channels:
        analyst, first = _analyst_and_channel(db_session, actor_id)
        created.append(first)
        for index in range(2, channels + 1):
            extra = Channel(analyst_id=analyst.id,
                            telegram_channel_id=-1000000000000 - actor_id - index,
                            title=f"Preview Channel {index}", is_active=True)
            db_session.add(extra)
            created.append(extra)
        db_session.flush()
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
             "order_type": "MARKET", "entry": Decimal("49250"),
             "stop_loss": Decimal("47750"),
             "targets": [{"price": Decimal("50400"), "close_percent": 50.0},
                         {"price": Decimal("51700"), "close_percent": 50.0}],
             "market_slippage_pct": "0.10", "notes": "",
             "token": "refused-token",
             ch._MARKET_REVIEW_KEY: {"revision": "refused-token"}}
    if draft_channels is not None:
        draft["target_channel_ids"] = set(draft_channels)
    user_data = {ch.DRAFT_KEY: draft}
    if picker is not None:
        user_data[ch.CHANNEL_PICKER_KEY] = set(picker)
    message = NS(message_id=77, chat_id=actor_id, reply_text=AsyncMock(),
                 reply_html=AsyncMock())
    query = NS(edit_message_text=AsyncMock(),
               edit_message_reply_markup=AsyncMock(), message=message,
               from_user=NS(id=actor_id))
    update = NS(callback_query=query, effective_user=NS(id=actor_id, is_bot=False),
                effective_message=message, message=message)
    context = NS(user_data=user_data, bot_data={})
    state = asyncio.run(ch._renew_market_review(
        update, context, WebMarketReviewChanged(_SLIPPAGE_REFUSAL)))
    return state, draft, context, query, created


def _buttons(markup):
    return [b for row in markup.inline_keyboard for b in row]


def test_renewed_preview_keyboard_carries_real_approve_button(monkeypatch, db_session):
    from capitalguard.interfaces.telegram.keyboards import CallbackBuilder

    state, draft, _ctx, query, created = _renewed_face(
        monkeypatch, db_session, 9100782, channels=1)
    assert state == ch.AWAITING_REVIEW
    assert draft["token"] != "refused-token"  # a fresh signing, not the refused one
    assert draft["target_channel_ids"] == {created[0].telegram_channel_id}
    edit = query.edit_message_text.await_args
    assert f"📢 قنوات النشر المختارة: {created[0].title}" in edit.kwargs["text"]
    buttons = _buttons(edit.kwargs["reply_markup"])
    approve = [b for b in buttons if b.text == "✅ اعتماد ونشر"]
    assert len(approve) == 1
    parsed = CallbackBuilder.parse(approve[0].callback_data)
    assert parsed["action"] == "publish"
    assert draft["token"].startswith(parsed["params"][0])  # bound to this renewed review
    assert not any("اربط قناة" in b.text for b in buttons)


def test_renewed_preview_without_channels_declares_reason_and_link_save(
        monkeypatch, db_session):
    from capitalguard.interfaces.telegram.keyboards import CallbackBuilder

    state, draft, _ctx, query, _created = _renewed_face(
        monkeypatch, db_session, 9100783, channels=0)
    assert state == ch.AWAITING_REVIEW
    assert draft["target_channel_ids"] == set()
    edit = query.edit_message_text.await_args
    # The card itself declares why publishing is unavailable and the way out.
    assert "📢 لا قنوات مرتبطة مفعّلة بحسابك، فلا يمكن النشر بعد" in edit.kwargs["text"]
    assert "اربط قناة بالزر أدناه، أو احفظ هذه مسودة واستأنفها بعد الربط" in edit.kwargs["text"]
    buttons = _buttons(edit.kwargs["reply_markup"])
    actions = {CallbackBuilder.parse(b.callback_data)["action"]
               for b in buttons if b.callback_data}
    assert "publish" not in actions  # no approve button without an audience
    assert not any("اعتماد ونشر" in b.text for b in buttons)
    assert {"link_channel", "save_draft", "choose_channels", "cancel"} <= actions
    assert any("اربط قناة" in b.text for b in buttons)
    assert any("حفظ مسودة" in b.text for b in buttons)


def test_custom_selection_survives_failed_renewal_and_resume(
        monkeypatch, db_session):
    """Custom audience {-second only} -> renewal fails -> saved draft ->
    resume -> seeded draft -> final review: same audience, declared as
    the custom choice, never widened to all active channels."""
    from contextlib import nullcontext

    from capitalguard.config import settings
    from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
    from tests.test_webapp_analyst_preview_confirm import (
        _analyst_and_channel, _creation_service)
    from capitalguard.infrastructure.db.models import Channel

    actor_id = 9100784
    analyst, first = _analyst_and_channel(db_session, actor_id)
    second = Channel(analyst_id=analyst.id,
                     telegram_channel_id=-1000000000000 - actor_id - 2,
                     title="Preview Channel 2", is_active=True)
    db_session.add(second)
    db_session.flush()
    custom = {second.telegram_channel_id}

    # 1. Renewal fails: the guided save must keep the custom audience.
    draft = {"asset": "BTCUSDT", "market": "Futures", "side": "LONG",
             "order_type": "MARKET", "entry": Decimal("49250"),
             "stop_loss": Decimal("47750"),
             "targets": [{"price": Decimal("50400"), "close_percent": 50.0},
                         {"price": Decimal("51700"), "close_percent": 50.0}],
             "market_slippage_pct": "0.10", "notes": "", "raw_text": "BTCUSDT MARKET",
             "token": "refused-token", "target_channel_ids": set(custom),
             ch._MARKET_REVIEW_KEY: {"revision": "refused-token"}}
    context = NS(user_data={ch.DRAFT_KEY: draft,
                            ch.CHANNEL_PICKER_KEY: set(custom)}, bot_data={})
    message = NS(message_id=77, chat_id=actor_id, reply_text=AsyncMock(),
                 reply_html=AsyncMock())
    query = NS(edit_message_text=AsyncMock(), message=message,
               from_user=NS(id=actor_id))
    update = NS(callback_query=query, effective_user=NS(id=actor_id, is_bot=False),
                effective_message=message, message=message)

    async def cannot_renew(_update, _ctx):
        return ch.AWAITING_PRICES

    real_show_review_card = ch.show_review_card
    monkeypatch.setattr(ch, "show_review_card", cannot_renew)
    state = asyncio.run(ch._renew_market_review(
        update, context, WebMarketReviewChanged(_SLIPPAGE_REFUSAL)))
    assert state == ConversationHandler.END
    monkeypatch.setattr(ch, "show_review_card", real_show_review_card)
    saved = context.user_data[tsh.SAVED_DRAFT_KEY]
    assert saved["target_channel_ids"] == sorted(custom)
    assert ch.CHANNEL_PICKER_KEY not in context.user_data  # picker is gone; the save carries it

    # 2. Resume opens a preview carrying that exact audience, declared.
    captured = {}

    async def capture_preview(_message, _ctx, preview, **_kw):
        captured["preview"] = preview

    monkeypatch.setattr(tsh, "send_creation_preview", capture_preview)
    resume_query = NS(data="txtrec:resume:saved", answer=AsyncMock(),
                      edit_message_text=AsyncMock(), message=message,
                      from_user=NS(id=actor_id))
    asyncio.run(tsh.text_signal_callback(
        NS(callback_query=resume_query), context))
    preview = captured["preview"]
    assert preview["target_channel_ids"] == custom
    assert "اختيارك المحفوظ كما هو (1 قناة)" in tsh.render_preview_card(preview)

    # 3. Approval seeds the draft with it; the final review signs exactly
    #    that audience and declares it as the custom choice.
    preview["shares_choice"] = "as_written"
    seeded = tsh.seed_draft_from_preview(preview)
    assert seeded["target_channel_ids"] == custom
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
    review_message = NS(message_id=88, chat_id=actor_id,
                        reply_text=AsyncMock(), reply_html=AsyncMock())
    review_update = NS(callback_query=None,
                       effective_user=NS(id=actor_id, is_bot=False),
                       effective_message=review_message, message=review_message)
    review_context = NS(user_data={ch.DRAFT_KEY: seeded}, bot_data={})
    assert asyncio.run(ch.show_review_card(review_update, review_context)) == ch.AWAITING_REVIEW
    assert seeded["target_channel_ids"] == custom  # not {first, second}
    assert review_context.user_data[ch.CHANNEL_PICKER_KEY] == custom
    rendered = review_message.reply_html.await_args.args[0]
    assert "📢 قنوات النشر المختارة: Preview Channel 2" in rendered
    assert rendered.split("قنوات النشر المختارة:")[1].split("\n")[0].strip() == second.title
    assert "اختيارك المخصص كما هو، لم يُستبدل بالافتراضي" in rendered
    buttons = _buttons(review_message.reply_html.await_args.kwargs["reply_markup"])
    assert any(b.text == "✅ اعتماد ونشر" for b in buttons)


def test_explicitly_empty_selection_is_preserved_not_widened():
    ctx = NS(user_data={})
    assert tsh.save_draft(ctx, {"asset": "BTCUSDT", "raw_text": "x",
                                "target_channel_ids": set()}) == "saved"
    assert ctx.user_data[tsh.SAVED_DRAFT_KEY]["target_channel_ids"] == []
    # No selection made at all stays absent, so the declared default applies.
    ctx2 = NS(user_data={})
    tsh.save_draft(ctx2, {"asset": "BTCUSDT", "raw_text": "x"})
    assert "target_channel_ids" not in ctx2.user_data[tsh.SAVED_DRAFT_KEY]


# --- 5: reviewer 20308 — channel dies between save and resume -------------

def _reselection_setup(monkeypatch, db_session, actor_id, channels=3):
    """Analyst with `channels` active channels + the real preview service."""
    from contextlib import nullcontext

    from capitalguard.config import settings
    from capitalguard.infrastructure.db.models import Channel
    from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
    from tests.test_webapp_analyst_preview_confirm import (
        _analyst_and_channel, _creation_service)

    analyst, first = _analyst_and_channel(db_session, actor_id)
    created = [first]
    for index in range(2, channels + 1):
        extra = Channel(analyst_id=analyst.id,
                        telegram_channel_id=-1000000000000 - actor_id - index,
                        title=f"Preview Channel {index}", is_active=True)
        db_session.add(extra)
        created.append(extra)
    db_session.flush()
    monkeypatch.setattr(settings, "API_KEY", "fixture-preview-key")
    service = _creation_service(with_outbox=True)
    service.alert_service = NS(observed_card_quote=lambda asset, market:
        CardObservedQuote(asset, market, "BINANCE_WS", Decimal("49250"),
                          datetime.now(timezone.utc)))
    service.price_service.get_cached_price = AsyncMock(
        return_value=Decimal("49250"))
    monkeypatch.setattr(ch, "independent_read_session",
                        lambda: nullcontext(db_session))
    monkeypatch.setattr(ch, "get_service",
                        lambda _, name, _type: service
                        if name == "creation_service" else service.price_service)
    return analyst, created


def _market_values():
    return {"asset": "BTCUSDT", "market": "Futures", "side": "LONG",
            "order_type": "MARKET", "entry": Decimal("49250"),
            "stop_loss": Decimal("47750"),
            "targets": [{"price": Decimal("50400"), "close_percent": 50.0},
                        {"price": Decimal("51700"), "close_percent": 50.0}],
            "market_slippage_pct": "0.10", "notes": ""}


def _press_picker(context, analyst, db_session, actor_id, callback_data):
    """Press one real picker button through channel_picker_handler."""
    import inspect

    message = NS(message_id=99, chat_id=actor_id, reply_text=AsyncMock(),
                 reply_html=AsyncMock())
    query = NS(id="picker-press", data=callback_data, answer=AsyncMock(),
               edit_message_text=AsyncMock(),
               edit_message_reply_markup=AsyncMock(), message=message,
               from_user=NS(id=actor_id))
    update = NS(callback_query=query,
                effective_user=NS(id=actor_id, is_bot=False),
                effective_message=message, message=message)
    context.user_data[ch.LAST_ACTIVITY_KEY_CREATION] = time.time()
    state = asyncio.run(inspect.unwrap(ch.channel_picker_handler)(
        update, context, db_session=db_session, db_user=analyst))
    return state, query


def _button(markup, text):
    return next(b for b in _buttons(markup) if b.text == text)


def test_channel_deactivating_between_save_and_resume_recovers_by_reselection(
        monkeypatch, db_session):
    actor_id = 9100785
    analyst, (first, second, third) = _reselection_setup(
        monkeypatch, db_session, actor_id)

    # Save with a custom audience {second only}; then it deactivates.
    context = NS(user_data={}, bot_data={})
    assert tsh.save_draft(context, {
        **_market_values(), "raw_text": "BTCUSDT MARKET",
        "shares_choice": "as_written",
        "target_channel_ids": {second.telegram_channel_id}}) == "saved"
    saved = context.user_data[tsh.SAVED_DRAFT_KEY]
    assert saved["target_channel_ids"] == [second.telegram_channel_id]
    second.is_active = False
    db_session.flush()

    # Resume carries the preserved selection exactly (not widened).
    captured = {}

    async def capture_preview(_message, _ctx, preview, **_kw):
        captured["preview"] = preview

    monkeypatch.setattr(tsh, "send_creation_preview", capture_preview)
    message = NS(message_id=77, chat_id=actor_id, reply_text=AsyncMock(),
                 reply_html=AsyncMock())
    resume_query = NS(data="txtrec:resume:saved", answer=AsyncMock(),
                      edit_message_text=AsyncMock(), message=message,
                      from_user=NS(id=actor_id))
    asyncio.run(tsh.text_signal_callback(
        NS(callback_query=resume_query), context))
    preview = captured["preview"]
    assert preview["target_channel_ids"] == {second.telegram_channel_id}
    seeded = tsh.seed_draft_from_preview(preview)
    assert seeded["target_channel_ids"] == {second.telegram_channel_id}

    # Approval hits the refusal: real reselection opens there, not the
    # bare prices state and not a promise of a nonexistent path.
    review_context = NS(user_data={ch.DRAFT_KEY: seeded}, bot_data={})
    review_message = NS(message_id=88, chat_id=actor_id,
                        reply_text=AsyncMock(), reply_html=AsyncMock())
    review_update = NS(callback_query=None,
                       effective_user=NS(id=actor_id, is_bot=False),
                       effective_message=review_message, message=review_message)
    state = asyncio.run(ch.show_review_card(review_update, review_context))
    assert state == ch.AWAITING_CHANNELS
    face = review_message.reply_html.await_args
    assert "أعد اختيار قنوات النشر" in face.args[0]
    assert "«Preview Channel 2» لم تعد مرتبطة مفعّلة بحسابك" in face.args[0]
    assert "أُزيلت من اختيارك وحدها ولم تُستبدل بأي قناة أخرى" in face.args[0]
    assert "قيم توصيتك كما هي لم تتغير" in face.args[0]
    assert "الوقف 47750" in face.args[0] and "50400" in face.args[0]
    # Dead id removed declared; audience NOT widened to {first, third}.
    assert seeded["target_channel_ids"] == set()
    assert review_context.user_data[ch.CHANNEL_PICKER_KEY] == set()
    assert seeded["stop_loss"] == Decimal("47750")
    assert seeded["market_slippage_pct"] == "0.10"
    markup = face.kwargs["reply_markup"]
    assert _button(markup, "💾 حفظ مسودة") is not None
    assert _button(markup, "❌ إلغاء الإنشاء") is not None

    # The dead channel cannot be re-added from the picker.
    dead_button = _button(markup, "⛔ غير مفعّلة للنشر — Preview Channel 2")
    state, query = _press_picker(
        review_context, analyst, db_session, actor_id,
        dead_button.callback_data)
    assert state == ch.AWAITING_CHANNELS
    assert review_context.user_data[ch.CHANNEL_PICKER_KEY] == set()
    assert "فلم تُضف إلى اختيارك" in query.edit_message_text.await_args.kwargs["text"]

    # Pick the third channel only; confirm signs exactly that audience.
    third_button = _button(markup, "⬜ Preview Channel 3")
    state, _query = _press_picker(
        review_context, analyst, db_session, actor_id,
        third_button.callback_data)
    assert state == ch.AWAITING_CHANNELS
    assert review_context.user_data[ch.CHANNEL_PICKER_KEY] == {
        third.telegram_channel_id}
    confirm = next(b for b in _buttons(markup)
                   if b.text.startswith("🔎 مراجعة المختارة"))
    state, query = _press_picker(
        review_context, analyst, db_session, actor_id, confirm.callback_data)
    assert state == ch.AWAITING_REVIEW
    assert seeded["target_channel_ids"] == {third.telegram_channel_id}
    edit = query.edit_message_text.await_args
    declared = edit.kwargs["text"].split("قنوات النشر المختارة:")[1].split("\n")[0]
    assert declared.strip() == "Preview Channel 3"  # first never added
    assert any(b.text == "✅ اعتماد ونشر"
               for b in _buttons(edit.kwargs["reply_markup"]))
    assert seeded["stop_loss"] == Decimal("47750")
    assert [t["price"] for t in seeded["targets"]] == [
        Decimal("50400"), Decimal("51700")]


def test_reselection_keeps_still_active_remainder_for_fixed_order(
        monkeypatch, db_session):
    actor_id = 9100786
    analyst, (first, second, third) = _reselection_setup(
        monkeypatch, db_session, actor_id)
    second.is_active = False
    db_session.flush()
    draft = {**_market_values(), "order_type": "LIMIT",
             "entry": Decimal("49000"),
             "target_channel_ids": {second.telegram_channel_id,
                                    third.telegram_channel_id}}
    draft.pop("market_slippage_pct")
    context = NS(user_data={ch.DRAFT_KEY: draft}, bot_data={})
    message = NS(message_id=88, chat_id=actor_id, reply_text=AsyncMock(),
                 reply_html=AsyncMock())
    update = NS(callback_query=None,
                effective_user=NS(id=actor_id, is_bot=False),
                effective_message=message, message=message)
    assert asyncio.run(ch.show_review_card(update, context)) == ch.AWAITING_CHANNELS
    face = message.reply_html.await_args
    assert "بقية اختيارك كما هو ومحددة الآن: Preview Channel 3" in face.args[0]
    assert "الدخول 49000" in face.args[0]
    # Remainder kept exactly; first (active, unchosen) never added.
    assert draft["target_channel_ids"] == {third.telegram_channel_id}
    assert context.user_data[ch.CHANNEL_PICKER_KEY] == {
        third.telegram_channel_id}
    confirm = next(b for b in _buttons(face.kwargs["reply_markup"])
                   if b.text.startswith("🔎 مراجعة المختارة"))
    state, query = _press_picker(
        context, analyst, db_session, actor_id, confirm.callback_data)
    assert state == ch.AWAITING_REVIEW
    assert draft["target_channel_ids"] == {third.telegram_channel_id}
    assert draft["entry"] == Decimal("49000")
    edit = query.edit_message_text.await_args
    declared = edit.kwargs["text"].split("قنوات النشر المختارة:")[1].split("\n")[0]
    assert declared.strip() == "Preview Channel 3"
    assert any(b.text == "✅ اعتماد ونشر"
               for b in _buttons(edit.kwargs["reply_markup"]))


def test_renewal_opens_reselection_instead_of_saving_dead_ids(
        monkeypatch, db_session):
    actor_id = 9100787
    analyst, (first, second) = _reselection_setup(
        monkeypatch, db_session, actor_id, channels=2)
    second.is_active = False
    db_session.flush()
    draft = {**_market_values(), "raw_text": "BTCUSDT MARKET",
             "token": "refused-token",
             "target_channel_ids": {second.telegram_channel_id},
             ch._MARKET_REVIEW_KEY: {"revision": "refused-token"}}
    context = NS(user_data={ch.DRAFT_KEY: draft,
                            ch.CHANNEL_PICKER_KEY: {second.telegram_channel_id}},
                 bot_data={})
    message = NS(message_id=77, chat_id=actor_id, reply_text=AsyncMock(),
                 reply_html=AsyncMock())
    query = NS(edit_message_text=AsyncMock(),
               edit_message_reply_markup=AsyncMock(), message=message,
               from_user=NS(id=actor_id))
    update = NS(callback_query=query,
                effective_user=NS(id=actor_id, is_bot=False),
                effective_message=message, message=message)
    state = asyncio.run(ch._renew_market_review(
        update, context, WebMarketReviewChanged(_SLIPPAGE_REFUSAL)))
    # Reselection, not END-with-saved-dead-ids: the loop is broken here.
    assert state == ch.AWAITING_CHANNELS
    assert tsh.SAVED_DRAFT_KEY not in context.user_data
    assert draft["target_channel_ids"] == set()
    assert context.user_data[ch.CHANNEL_PICKER_KEY] == set()
    assert draft["stop_loss"] == Decimal("47750")
    face = query.edit_message_text.await_args
    assert "أعد اختيار قنوات النشر" in face.kwargs["text"]

    # Saving from reselection persists the cleaned selection, not the dead id.
    save_button = _button(face.kwargs["reply_markup"], "💾 حفظ مسودة")
    state, _query = _press_picker(
        context, analyst, db_session, actor_id, save_button.callback_data)
    assert state == ConversationHandler.END
    saved = context.user_data[tsh.SAVED_DRAFT_KEY]
    assert saved["target_channel_ids"] == []
    assert saved["asset"] == "BTCUSDT" and str(saved["stop_loss"]) == "47750"


def test_reselection_without_any_active_channel_guides_to_link_and_save(
        monkeypatch, db_session):
    actor_id = 9100788
    analyst, (only,) = _reselection_setup(
        monkeypatch, db_session, actor_id, channels=1)
    only.is_active = False
    db_session.flush()
    draft = {**_market_values(),
             "target_channel_ids": {only.telegram_channel_id}}
    context = NS(user_data={ch.DRAFT_KEY: draft}, bot_data={})
    message = NS(message_id=88, chat_id=actor_id, reply_text=AsyncMock(),
                 reply_html=AsyncMock())
    update = NS(callback_query=None,
                effective_user=NS(id=actor_id, is_bot=False),
                effective_message=message, message=message)
    assert asyncio.run(ch.show_review_card(update, context)) == ch.AWAITING_CHANNELS
    face = message.reply_html.await_args
    assert "لا قنوات مفعّلة متاحة للاختيار الآن" in face.args[0]
    assert "/link_channel" in face.args[0]
    assert draft["target_channel_ids"] == set()
    save_button = _button(face.kwargs["reply_markup"], "💾 حفظ مسودة")
    state, _query = _press_picker(
        context, analyst, db_session, actor_id, save_button.callback_data)
    assert state == ConversationHandler.END
    saved = context.user_data[tsh.SAVED_DRAFT_KEY]
    assert saved["target_channel_ids"] == []  # dead id never re-saved
    assert saved["asset"] == "BTCUSDT" and str(saved["stop_loss"]) == "47750"
    assert [str(t["price"]) for t in saved["targets"]] == ["50400", "51700"]


# --- 6: reviewer 20324/20326 — unlinked/deleted naming + publish refusal --

def _catalogued(db_session, channel):
    """Link a fixture channel to its canonical catalog identity, as the
    real link path (ChannelRepository.add) does when it is linked."""
    from capitalguard.application.services.identity_service import IdentityService

    catalog = IdentityService.ensure_channel_catalog(
        db_session, channel.telegram_channel_id, title=channel.title)
    channel.channel_catalog_id = catalog.id
    db_session.flush()
    return catalog


@pytest.mark.parametrize("mode", ["unlinked", "deleted"])
def test_unlinked_or_deleted_channel_named_from_catalog_not_reselectable(
        monkeypatch, db_session, mode):
    from capitalguard.infrastructure.db.models import Channel, ChannelCatalog
    from capitalguard.infrastructure.db.repository import ChannelRepository

    actor_id = 9100790 if mode == "unlinked" else 9100791
    analyst, (first, second, third) = _reselection_setup(
        monkeypatch, db_session, actor_id)
    catalog = _catalogued(db_session, second)
    dead_id = second.telegram_channel_id
    draft = {**_market_values(),
             "target_channel_ids": {dead_id, third.telegram_channel_id}}
    if mode == "unlinked":
        # The real unlink path: confirm_unlink_channel deletes the link row.
        ChannelRepository(db_session).delete(second)
    else:
        # Row deleted outright, catalog identity deactivated too: the name
        # must still be declared from the catalog, never invented.
        db_session.delete(second)
        catalog.is_active = False
    db_session.flush()
    assert db_session.query(Channel).filter_by(
        telegram_channel_id=dead_id).one_or_none() is None
    assert db_session.query(ChannelCatalog).filter_by(
        telegram_channel_id=dead_id).one().title == "Preview Channel 2"

    context = NS(user_data={ch.DRAFT_KEY: draft}, bot_data={})
    message = NS(message_id=88, chat_id=actor_id, reply_text=AsyncMock(),
                 reply_html=AsyncMock())
    update = NS(callback_query=None,
                effective_user=NS(id=actor_id, is_bot=False),
                effective_message=message, message=message)
    assert asyncio.run(ch.show_review_card(update, context)) == ch.AWAITING_CHANNELS
    face = message.reply_html.await_args
    # Declared by its catalog name, not as an anonymous saved choice.
    assert "«Preview Channel 2» لم تعد مرتبطة مفعّلة بحسابك" in face.args[0]
    assert "قناة من اختيارك المحفوظ" not in face.args[0]
    assert "بقية اختيارك كما هو ومحددة الآن: Preview Channel 3" in face.args[0]
    assert draft["target_channel_ids"] == {third.telegram_channel_id}
    assert context.user_data[ch.CHANNEL_PICKER_KEY] == {
        third.telegram_channel_id}
    # Naming never resurrects it as selectable: no button carries its
    # title or its id, while the live remainder stays listed selected.
    buttons = _buttons(face.kwargs["reply_markup"])
    assert not any("Preview Channel 2" in b.text for b in buttons)
    assert not any(str(dead_id) in (b.callback_data or "") for b in buttons)
    assert _button(face.kwargs["reply_markup"], "✅ Preview Channel 3") is not None
    assert _button(face.kwargs["reply_markup"], "⬜ Preview Channel") is not None

    # Confirming signs exactly the remainder; the dead channel is not in
    # the declared audience and the values are untouched.
    confirm = next(b for b in buttons if b.text.startswith("🔎 مراجعة المختارة"))
    state, query = _press_picker(
        context, analyst, db_session, actor_id, confirm.callback_data)
    assert state == ch.AWAITING_REVIEW
    assert draft["target_channel_ids"] == {third.telegram_channel_id}
    declared = query.edit_message_text.await_args.kwargs["text"].split(
        "قنوات النشر المختارة:")[1].split("\n")[0]
    assert declared.strip() == "Preview Channel 3"
    assert draft["stop_loss"] == Decimal("47750")


def test_channel_dying_after_signed_review_refused_at_publish_into_reselection(
        monkeypatch, db_session):
    import inspect

    from capitalguard.infrastructure.db.models import Recommendation
    from capitalguard.infrastructure.db.repository import ChannelRepository

    actor_id = 9100792
    analyst, (first, second) = _reselection_setup(
        monkeypatch, db_session, actor_id, channels=2)
    _catalogued(db_session, second)
    dead_id = second.telegram_channel_id
    draft = {**_market_values(),
             "target_channel_ids": {first.telegram_channel_id, dead_id}}
    context = NS(user_data={ch.DRAFT_KEY: draft}, bot_data={})
    message = NS(message_id=88, chat_id=actor_id, reply_text=AsyncMock(),
                 reply_html=AsyncMock())
    update = NS(callback_query=None,
                effective_user=NS(id=actor_id, is_bot=False),
                effective_message=message, message=message)
    # Signed review while both channels are live, publish button in hand.
    assert asyncio.run(ch.show_review_card(update, context)) == ch.AWAITING_REVIEW
    review_markup = message.reply_html.await_args.kwargs["reply_markup"]
    publish = _button(review_markup, "✅ اعتماد ونشر")

    # The channel is unlinked between that signing and the publish press.
    ChannelRepository(db_session).delete(second)
    db_session.flush()
    before = db_session.query(Recommendation).count()

    press_message = NS(message_id=89, chat_id=actor_id,
                       reply_text=AsyncMock(), reply_html=AsyncMock())
    query = NS(id="publish-press", data=publish.callback_data,
               answer=AsyncMock(), edit_message_text=AsyncMock(),
               edit_message_reply_markup=AsyncMock(), message=press_message,
               from_user=NS(id=actor_id))
    press_update = NS(callback_query=query,
                      effective_user=NS(id=actor_id, is_bot=False),
                      effective_message=press_message, message=press_message)
    context.user_data[ch.LAST_ACTIVITY_KEY_CREATION] = time.time()
    state = asyncio.run(inspect.unwrap(ch.review_handler)(
        press_update, context, db_session=db_session, db_user=analyst))

    # Refused at publish into real reselection — not published, not wiped.
    assert state == ch.AWAITING_CHANNELS
    assert db_session.query(Recommendation).count() == before
    face = query.edit_message_text.await_args
    assert "أعد اختيار قنوات النشر" in face.kwargs["text"]
    assert "«Preview Channel 2» لم تعد مرتبطة مفعّلة بحسابك" in face.kwargs["text"]
    assert "ولم يُنشر شيء" in face.kwargs["text"]
    assert "قيم توصيتك كما هي لم تتغير" in face.kwargs["text"]
    assert draft["target_channel_ids"] == {first.telegram_channel_id}
    assert context.user_data[ch.CHANNEL_PICKER_KEY] == {
        first.telegram_channel_id}
    assert draft["stop_loss"] == Decimal("47750")
    assert [t["price"] for t in draft["targets"]] == [
        Decimal("50400"), Decimal("51700")]
    buttons = _buttons(face.kwargs["reply_markup"])
    assert not any("Preview Channel 2" in b.text for b in buttons)
    assert not any(str(dead_id) in (b.callback_data or "") for b in buttons)
    assert _button(face.kwargs["reply_markup"], "✅ Preview Channel") is not None

    # The remainder can be re-signed from there for a fresh explicit approval.
    confirm = next(b for b in buttons if b.text.startswith("🔎 مراجعة المختارة"))
    state, query = _press_picker(
        context, analyst, db_session, actor_id, confirm.callback_data)
    assert state == ch.AWAITING_REVIEW
    assert draft["target_channel_ids"] == {first.telegram_channel_id}
    declared = query.edit_message_text.await_args.kwargs["text"].split(
        "قنوات النشر المختارة:")[1].split("\n")[0]
    assert declared.strip() == "Preview Channel"
    assert db_session.query(Recommendation).count() == before
