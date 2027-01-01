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
