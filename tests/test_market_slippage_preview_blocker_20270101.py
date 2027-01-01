"""MARKET slippage-band refusal timing + same-session correction (2027-01-01).

Diagnosis: the band protection (market_review_terms in Core preview and both
confirmation boundaries) is sound and untouched. The defect was timing and
correction: the first editable Telegram preview showed no band verdict, so
the refusal first appeared at approve-press, after the editable preview had
already been cleared, stranding the analyst in the bare prices state where
the named remedy (edit the slippage) did not exist.

These tests pin: the band blocker on the FIRST preview from a documented
quote fetched through the same source Core preview uses, LONG/SHORT and
boundary equality, correction by editing slippage/stop in the same session,
the editable preview returning after a Core review refusal, a named blocker
when no documented quote exists, and no band blocker for LIMIT/STOP_MARKET
or forwarded drafts.
"""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from telegram.ext import ConversationHandler

from capitalguard.application.services import web_venue_quote
from capitalguard.infrastructure.db.models import UserType
from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
from capitalguard.interfaces.telegram import conversation_handlers as ch
from capitalguard.interfaces.telegram import text_signal_handler as tsh

_UID = 9100778


@pytest.fixture(autouse=True)
def _clean_registries():
    tsh._EDIT_REGISTRY.clear()
    tsh._HANDOFF_CLAIMS.clear()
    yield
    tsh._EDIT_REGISTRY.clear()
    tsh._HANDOFF_CLAIMS.clear()


def _unwrap(fn):
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _preview(side="LONG", stop="95", targets=(("110", 100),), **over):
    p = tsh.new_preview_state(
        "BTCUSDT MARKET", {
            "asset": "BTCUSDT", "side": side, "entry": None, "stop_loss": stop,
            "targets": [{"price": price, "close_percent": share} for price, share in targets],
            "market": "Futures",
        }, 42, None)
    p["order_type"] = "MARKET"
    p["shares_choice"] = "as_written"
    p.update(over)
    return p


def _quote(price="100", market="Futures"):
    return CardObservedQuote("BTCUSDT", market, "BINANCE_WS", Decimal(price),
                             datetime.now(timezone.utc))


def _ctx(user_data=None, quote_price="100"):
    """Context whose creation service serves `quote_price` (None = no quote)."""
    timed = AsyncMock(return_value=_quote(quote_price) if quote_price else None)
    creation = NS(price_service=NS(get_timed_futures_quote=timed,
                                   get_timed_spot_quote=timed),
                  alert_service=NS(observed_card_quote=Mock(return_value=None)))
    return NS(user_data=user_data if user_data is not None else {},
              bot_data={"services": {"creation_service": creation}},
              bot=NS(username="b", edit_message_text=AsyncMock(),
                     edit_message_reply_markup=AsyncMock()))


def _message():
    return NS(text="BTCUSDT MARKET", message_id=42, chat_id=_UID,
              chat=NS(type="private"), from_user=NS(id=_UID),
              date=datetime.now(timezone.utc), reply_text=AsyncMock(),
              reply_html=AsyncMock(return_value=NS(message_id=555)))


def _approve_update(pid):
    q = NS(data=f"txtrec:ok:{pid}", answer=AsyncMock(), edit_message_text=AsyncMock(),
           message=NS(message_id=77, chat_id=_UID, chat=NS(type="private"),
                      reply_text=AsyncMock(), reply_html=AsyncMock(return_value=NS(message_id=888))),
           from_user=NS(id=_UID))
    return NS(callback_query=q, message=None, effective_message=q.message,
              effective_user=NS(id=_UID), effective_chat=NS(id=_UID, type="private")), q


def _band_blockers(preview):
    return [b for b in tsh.preview_blockers(preview) if "نطاق الانزلاق" in b]


# ---- band blocker on the first editable preview ----

def test_first_preview_names_band_crossing_with_documented_quote():
    # Observed 100, slippage 0.10% -> band 99.9-100.1; stop 99.95 is inside it.
    preview = _preview(stop="99.95")
    ctx = _ctx()
    message = _message()
    asyncio.run(tsh.send_creation_preview(message, ctx, preview))
    card = message.reply_html.await_args.args[0]
    assert "نطاق الانزلاق يتجاوز الوقف أو أقرب هدف" in card
    assert "السعر المرصود 100" in card and "99.9" in card and "100.1" in card
    assert "الوقف 99.95" in card and "أقرب هدف 110" in card
    assert _band_blockers(preview)
    assert tsh.get_preview(ctx) is preview


def test_approve_with_band_blocker_never_reaches_review_card(monkeypatch):
    show = AsyncMock(return_value=ch.AWAITING_REVIEW)
    monkeypatch.setattr(ch, "show_review_card", show)
    preview = _preview(stop="99.95")
    ctx = _ctx({tsh.PREVIEW_KEY: preview})
    asyncio.run(tsh.refresh_market_quote(ctx, preview))
    tsh.record_displayed_version(preview, 77)
    update, _q = _approve_update(preview["pid"])
    result = asyncio.run(_unwrap(ch.text_signal_approve_entry)(
        update, ctx, MagicMock(), NS(id=1)))
    assert result == ConversationHandler.END
    show.assert_not_awaited()
    assert tsh.get_preview(ctx) is preview  # still editable in this session
    assert ch.DRAFT_KEY not in ctx.user_data


@pytest.mark.parametrize("side,stop,targets", [
    ("LONG", "99.95", (("110", 100),)),    # stop inside the band
    ("LONG", "95", (("100.05", 100),)),    # nearest target inside the band
    ("LONG", "99.9", (("110", 100),)),     # stop exactly at the band edge
    ("SHORT", "100.05", (("90", 100),)),   # stop inside the band
    ("SHORT", "105", (("99.95", 100),)),   # nearest target inside the band
    ("SHORT", "100.1", (("90", 100),)),    # stop exactly at the band edge
])
def test_band_blocker_long_short_and_boundary_equality(side, stop, targets):
    preview = _preview(side=side, stop=stop, targets=targets)
    ctx = _ctx()
    asyncio.run(tsh.refresh_market_quote(ctx, preview))
    assert _band_blockers(preview), tsh.preview_blockers(preview)


def test_sound_levels_have_no_band_blocker_and_quote_line_shows():
    preview = _preview(stop="95")
    ctx = _ctx()
    asyncio.run(tsh.refresh_market_quote(ctx, preview))
    assert tsh.preview_blockers(preview) == []
    card = tsh.render_preview_card(preview)
    assert "السعر المرصود لفحص النطاق" in card and "100" in card
    assert "ليس سعر دخول مسجلاً" in card


# ---- correction in the same session ----

def test_editing_slippage_or_stop_in_same_session_clears_blocker(monkeypatch):
    preview = _preview(stop="99.95")
    ctx = _ctx({tsh.PREVIEW_KEY: preview})
    asyncio.run(tsh.refresh_market_quote(ctx, preview))
    assert _band_blockers(preview)
    # Narrow the slippage: band 99.99-100.01, stop 99.95 is outside it.
    edited = tsh.apply_preview_value_fields(preview, {"market_slippage_pct": "0.01"})
    assert not _band_blockers(edited)
    # Or move the stop out of the original band.
    edited_stop = tsh.apply_preview_value_fields(preview, {"stop": "99.5"})
    assert not _band_blockers(edited_stop)
    # The corrected preview approves into the signed review, no /newrec.
    preview.clear()
    preview.update(edited)
    tsh.record_displayed_version(preview, 77)
    show = AsyncMock(return_value=ch.AWAITING_REVIEW)
    monkeypatch.setattr(ch, "show_review_card", show)
    update, _q = _approve_update(preview["pid"])
    result = asyncio.run(_unwrap(ch.text_signal_approve_entry)(
        update, ctx, MagicMock(), NS(id=1)))
    assert result == ch.AWAITING_REVIEW
    show.assert_awaited_once()
    assert ctx.user_data[ch.DRAFT_KEY]["market_slippage_pct"] == "0.01"
    assert tsh.PREVIEW_KEY not in ctx.user_data  # cleared only after review shown


def test_core_review_refusal_returns_editable_preview(monkeypatch):
    # Local preview is sound at 100; Core review refuses (price moved).
    preview = _preview(stop="95")
    ctx = _ctx({tsh.PREVIEW_KEY: preview})
    asyncio.run(tsh.refresh_market_quote(ctx, preview))
    tsh.record_displayed_version(preview, 77)
    show = AsyncMock(return_value=ch.AWAITING_PRICES)
    monkeypatch.setattr(ch, "show_review_card", show)
    update, q = _approve_update(preview["pid"])
    result = asyncio.run(_unwrap(ch.text_signal_approve_entry)(
        update, ctx, MagicMock(), NS(id=1)))
    # Not the bare prices state: the same preview, values intact, editable.
    assert result == ConversationHandler.END
    assert tsh.get_preview(ctx) is preview
    assert preview["stop_loss"] == "95" and preview["targets"][0]["price"] == "110"
    assert ch.DRAFT_KEY not in ctx.user_data
    card = q.edit_message_text.await_args.args[0]
    assert "قابلة للتعديل" in card and "دون /newrec" in card
    keyboard = q.edit_message_text.await_args.kwargs["reply_markup"]
    callbacks = [b.callback_data or "" for row in keyboard.inline_keyboard for b in row]
    assert any(c.startswith("txtrec:ed:values:") for c in callbacks)
    assert any(c.startswith("txtrec:ok:") for c in callbacks)
    # Claim released: correcting and approving again in this session works.
    assert tsh.claim_preview_handoff(preview["pid"]) is True
    tsh.release_preview_handoff(preview["pid"])
    edited = tsh.apply_preview_value_fields(preview, {"market_slippage_pct": "0.05"})
    preview.clear()
    preview.update(edited)
    tsh.record_displayed_version(preview, 77)
    show.return_value = ch.AWAITING_REVIEW
    update, _q = _approve_update(preview["pid"])
    result = asyncio.run(_unwrap(ch.text_signal_approve_entry)(
        update, ctx, MagicMock(), NS(id=1)))
    assert result == ch.AWAITING_REVIEW
    assert ctx.user_data[ch.DRAFT_KEY]["market_slippage_pct"] == "0.05"


# ---- no documented quote: named blocker, never silent ----

def test_unavailable_quote_is_named_blocker_and_approve_retries(monkeypatch):
    preview = _preview(stop="95")
    ctx = _ctx({tsh.PREVIEW_KEY: preview}, quote_price=None)
    message = _message()
    asyncio.run(tsh.send_creation_preview(message, ctx, preview))
    card = message.reply_html.await_args.args[0]
    assert "لا يوجد سعر سوق موثّق وحديث الآن لفحص نطاق الانزلاق" in card
    show = AsyncMock(return_value=ch.AWAITING_REVIEW)
    monkeypatch.setattr(ch, "show_review_card", show)
    tsh.record_displayed_version(preview, 77)
    update, _q = _approve_update(preview["pid"])
    result = asyncio.run(_unwrap(ch.text_signal_approve_entry)(
        update, ctx, MagicMock(), NS(id=1)))
    assert result == ConversationHandler.END
    show.assert_not_awaited()
    assert tsh.get_preview(ctx) is preview
    # Quote returns: the same approve press path now proceeds, not stuck.
    ctx2 = _ctx(ctx.user_data, quote_price="100")
    tsh.record_displayed_version(preview, 77)
    update, _q = _approve_update(preview["pid"])
    result = asyncio.run(_unwrap(ch.text_signal_approve_entry)(
        update, ctx2, MagicMock(), NS(id=1)))
    assert result == ch.AWAITING_REVIEW
    show.assert_awaited_once()


# ---- no regression for other order types / forwarded drafts ----

@pytest.mark.parametrize("order_type", ["LIMIT", "STOP_MARKET"])
def test_no_band_blocker_for_limit_or_stop_market(order_type):
    preview = _preview(stop="99.95", order_type=order_type, entry="100")
    preview[tsh.MARKET_QUOTE_UNAVAILABLE_KEY] = True
    assert not _band_blockers(preview)
    assert not any("سعر سوق موثّق" in b for b in tsh.preview_blockers(preview))


def test_forwarded_market_draft_has_no_band_blocker():
    preview = _preview(stop="99.95", source="forward",
                       channel_info={"id": -1001, "title": "C"})
    preview[tsh.MARKET_QUOTE_UNAVAILABLE_KEY] = True
    assert not _band_blockers(preview)


def test_asset_change_voids_quote_until_fresh_fetch():
    preview = _preview(stop="95")
    ctx = _ctx()
    asyncio.run(tsh.refresh_market_quote(ctx, preview))
    edited = tsh.apply_preview_value_fields(preview, {"asset": "ETHUSDT"})
    assert tsh.MARKET_QUOTE_KEY not in edited
    assert any("سعر سوق موثّق" in b for b in tsh.preview_blockers(edited))


# ---- bare prices state: format with example + explicit slippage edit ----

def _prices_ctx(monkeypatch, text):
    draft = {"asset": "BTCUSDT", "market": "Futures", "side": "LONG",
             "order_type": "MARKET"}
    message = NS(text=text, message_id=7, chat_id=_UID, chat=NS(type="private"),
                 from_user=NS(id=_UID, is_bot=False), date=datetime.now(timezone.utc),
                 reply_text=AsyncMock(),
                 reply_html=AsyncMock(return_value=NS(message_id=99)),
                 forward_origin=None)
    update = NS(message=message, effective_message=message,
                effective_user=message.from_user, callback_query=None,
                effective_chat=message.chat)
    ctx = NS(user_data={ch.DRAFT_KEY: draft}, bot_data={})
    monkeypatch.setattr(ch, "handle_timeout", AsyncMock(return_value=False))
    monkeypatch.setattr(ch, "get_service", lambda *a, **k: NS())
    return update, ctx, draft, message


def test_prices_state_accepts_explicit_slippage_token(monkeypatch):
    update, ctx, draft, _message_ = _prices_ctx(monkeypatch, "99.95 110@100 slippage=0.01")
    editable = AsyncMock(return_value=ConversationHandler.END)
    monkeypatch.setattr(ch, "_editable_method_preview", editable)
    outcome = asyncio.run(ch.prices_handler(update, ctx))
    assert outcome == ConversationHandler.END
    assert draft["market_slippage_pct"] == "0.01"
    assert str(draft["stop_loss"]) == "99.95"
    assert draft["targets"][0]["price"] == Decimal("110")


def test_prices_state_refusal_carries_format_and_slippage_remedy(monkeypatch):
    update, ctx, _draft, message = _prices_ctx(monkeypatch, "99.95 110@100 slippage=9")
    outcome = asyncio.run(ch.prices_handler(update, ctx))
    assert outcome == ch.AWAITING_PRICES
    reply = message.reply_text.await_args.args[0]
    assert "slippage=0.05" in reply and "95 110@100" in reply


# ---- values-save refresh scope (reviewer blocker 20053/20054) ----
# A correction save used to fetch a live quote on EVERY save, even when
# only stop/targets/slippage changed. The declared bound: a values save
# fetches fresh only when the quote's identity changes (asset, market, or
# entering MARKET); otherwise the band blocker recomputes on the stored
# quote, as a Web values save does. These run the full correction flow
# (values prompt -> reply -> text_signal_correction -> card re-render),
# not apply_preview_value_fields alone.

def _stored_quote(preview, price="100"):
    preview[tsh.MARKET_QUOTE_KEY] = {
        "price": price, "source": "BINANCE_WS", "asset": "BTCUSDT",
        "market": "Futures",
        "observed_at": datetime.now(timezone.utc).isoformat()}
    return dict(preview[tsh.MARKET_QUOTE_KEY])


def _correction_ctx(monkeypatch, preview, resolver):
    monkeypatch.setattr(web_venue_quote, "resolve_web_venue_quote", resolver)
    monkeypatch.setattr(tsh, "_is_analyst_user", lambda *_: True)
    monkeypatch.setattr(tsh, "_resolve_db_user", lambda *_: NS(is_active=True))
    ctx = _ctx({tsh.PREVIEW_KEY: preview})
    ctx.bot.delete_message = AsyncMock()
    preview["card_message_id"] = 77
    tsh.record_displayed_version(preview, 77)
    return ctx


async def _save_values(ctx, preview, text):
    """Open the values prompt on the card, then reply with the edit."""
    query = NS(from_user=NS(id=_UID), answer=AsyncMock(),
               message=NS(message_id=77, chat_id=_UID, chat=NS(type="private"),
                          reply_html=AsyncMock(return_value=NS(message_id=91))))
    await tsh._open_values_prompt(NS(callback_query=query), ctx,
                                  NS(is_active=True), preview)
    assert (_UID, 91) in tsh._EDIT_REGISTRY
    message = NS(text=text, chat_id=_UID, chat=NS(type="private"),
                 from_user=NS(id=_UID), reply_to_message=NS(message_id=91),
                 reply_text=AsyncMock(),
                 reply_html=AsyncMock(return_value=NS(message_id=555)))
    await tsh.text_signal_correction(NS(message=message), ctx)
    assert not message.reply_text.called, message.reply_text.await_args
    ctx.bot.edit_message_text.assert_awaited_once()
    return ctx.bot.edit_message_text.await_args.kwargs["text"]


@pytest.mark.parametrize("initial_stop,text,expect_blocker", [
    ("99.95", "stop=99.5", False),                 # stop leaves the band
    ("95", "targets=100.05@100", True),            # target enters the band
    ("99.95", "market_slippage_pct=0.01", False),  # narrower band clears it
])
def test_values_save_without_identity_change_never_calls_resolver(
        monkeypatch, initial_stop, text, expect_blocker):
    preview = _preview(stop=initial_stop)
    stored = _stored_quote(preview)
    assert bool(_band_blockers(preview)) is not expect_blocker
    resolver = AsyncMock(side_effect=AssertionError(
        "live quote fetch on a stop/targets/slippage save"))
    ctx = _correction_ctx(monkeypatch, preview, resolver)
    card = asyncio.run(_save_values(ctx, preview, text))
    resolver.assert_not_awaited()
    timed = ctx.bot_data["services"]["creation_service"].price_service
    timed.get_timed_futures_quote.assert_not_awaited()
    # The verdict recomputed on the stored quote, which is untouched.
    assert preview[tsh.MARKET_QUOTE_KEY] == stored
    assert bool(_band_blockers(preview)) is expect_blocker
    assert ("نطاق الانزلاق يتجاوز الوقف أو أقرب هدف" in card) is expect_blocker


def test_values_save_with_unavailable_quote_stays_named_without_fetch(monkeypatch):
    preview = _preview(stop="95")
    preview[tsh.MARKET_QUOTE_UNAVAILABLE_KEY] = True
    resolver = AsyncMock(side_effect=AssertionError(
        "live quote fetch on a stop-only save"))
    ctx = _correction_ctx(monkeypatch, preview, resolver)
    card = asyncio.run(_save_values(ctx, preview, "stop=94"))
    resolver.assert_not_awaited()
    assert preview[tsh.MARKET_QUOTE_UNAVAILABLE_KEY] is True
    assert "لا يوجد سعر سوق موثّق وحديث الآن" in card


@pytest.mark.parametrize("text,over,quote", [
    ("asset=ETHUSDT", {},
     CardObservedQuote("ETHUSDT", "Futures", "BINANCE_WS", Decimal("100"),
                       datetime.now(timezone.utc))),
    ("market=Spot", {},
     CardObservedQuote("BTCUSDT", "Spot", "BINANCE_WS", Decimal("100"),
                       datetime.now(timezone.utc))),
    ("order_type=MARKET", {"order_type": "LIMIT", "entry": "100"}, _quote()),
])
def test_values_save_with_identity_change_fetches_fresh_quote_once(
        monkeypatch, text, over, quote):
    preview = _preview(stop="95", **over)
    if preview["order_type"] == "MARKET":
        _stored_quote(preview)
    resolver = AsyncMock(return_value=(quote, 60000))
    ctx = _correction_ctx(monkeypatch, preview, resolver)
    asyncio.run(_save_values(ctx, preview, text))
    resolver.assert_awaited_once()
    assert resolver.await_args.args[2:] == (quote.symbol, quote.market)
    assert resolver.await_args.kwargs == {"cached_only": False}
    assert preview[tsh.MARKET_QUOTE_KEY]["asset"] == quote.symbol
    assert preview[tsh.MARKET_QUOTE_KEY]["market"] == quote.market
    assert tsh.MARKET_QUOTE_UNAVAILABLE_KEY not in preview
    assert not _band_blockers(preview)


def test_leaving_market_on_values_save_never_fetches(monkeypatch):
    preview = _preview(stop="95")
    _stored_quote(preview)
    resolver = AsyncMock(side_effect=AssertionError(
        "live quote fetch while leaving MARKET"))
    ctx = _correction_ctx(monkeypatch, preview, resolver)
    asyncio.run(_save_values(ctx, preview, "order_type=LIMIT\nentry=100"))
    resolver.assert_not_awaited()
    assert preview["order_type"] == "LIMIT"
    assert tsh.MARKET_QUOTE_KEY not in preview
    assert tsh.MARKET_QUOTE_UNAVAILABLE_KEY not in preview
