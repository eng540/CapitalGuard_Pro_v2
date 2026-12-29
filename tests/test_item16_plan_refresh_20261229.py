"""Item 16 (2026-12-29): refresh button on an active PLAN card.

Live-proven defect: an active structured-plan (PLAN) recommendation's
management card carried only «رجوع» — the whole analyst panel, including
the read-only «تحديث السعر», was hidden by the native_order_kind guard,
so the observed price could not be refreshed without leaving the card.
The state-changing panel actions stay hidden for PLAN (its lifecycle is
the ordered plan engine's; manual actions are refused without an ordered
exit proof); refresh alone is offered, and the observed price names the
venue it was recorded on.
"""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
from capitalguard.interfaces.telegram import management_handlers as mh
from capitalguard.interfaces.telegram.keyboards import analyst_control_panel_keyboard
from capitalguard.interfaces.telegram.schemas import TypedCallback
from capitalguard.interfaces.telegram.ui_texts import (
    _live_price_observed_stamp, build_trade_card_text,
)

PANEL_ACTIONS = ("إغلاق جزئي", "إغلاق كلي", "إدارة المخاطرة", "تعديل البيانات")


def pos(**over):
    base = dict(
        id=4, asset=NS(value="BTCUSDT"), side="LONG", status="ACTIVE",
        order_type="LIMIT", market="Futures", leverage_x=None,
        entry=Decimal(48600), stop_loss=Decimal(47800),
        targets=NS(values=[NS(price=Decimal(49400), close_percent=50),
                           NS(price=Decimal(49900), close_percent=50)]),
        events=[], open_size_percent=Decimal(100), exit_price=None,
        closed_at=None, activated_at=None, created_at=None,
        native_order_kind="PLAN", native_acceptance_revision=None,
        entry_plan_terms=None, notes=None,
        source_type="ANALYST_RECOMMENDATION", display_ref=None, public_ref=None,
        unified_status="ACTIVE", is_user_trade=False,
    )
    base.update(over)
    return NS(**base)


def quote(price="47909.90", *, market="Futures", source="BINANCE_REST"):
    return CardObservedQuote("BTCUSDT", market, source, Decimal(price),
                             datetime.now(timezone.utc))


def show_card(monkeypatch, position, quotes):
    """Run PortfolioController.show_position (the refresh press itself)
    with a stubbed trade/price service; return (text, button labels,
    callback data) of the edited card message."""
    holder = {"quotes": list(quotes)}

    class PriceSvc:
        async def get_timed_futures_quote(self, symbol):
            assert symbol == "BTCUSDT"
            return holder["quotes"].pop(0)

        async def get_timed_spot_quote(self, symbol):
            assert symbol == "BTCUSDT"
            return holder["quotes"].pop(0)

    trade = NS(get_position_details_for_user=lambda *a: position)
    services = {"trade_service": trade, "price_service": PriceSvc()}
    monkeypatch.setattr(mh, "get_service",
                        lambda c, name, *a, **k: services[name])
    bot = NS(username="cg_test_lab_540_bot", edit_message_text=AsyncMock())
    context = NS(bot=bot, bot_data={"services": {}}, user_data={})
    update = NS(
        effective_chat=NS(type="private", id=1),
        effective_user=NS(id=1),
        callback_query=NS(answer=AsyncMock(),
                          message=NS(chat_id=1, message_id=18925)),
    )
    db_user = NS(id=1, telegram_user_id=1)
    asyncio.run(mh.PortfolioController.show_position(
        update, context, None, db_user, TypedCallback("pos", "sh", ["rec", "4"])))
    call = bot.edit_message_text.await_args
    text, markup = call.kwargs["text"], call.kwargs["reply_markup"]
    buttons = [b for row in markup.inline_keyboard for b in row]
    return text, [b.text for b in buttons], [b.callback_data for b in buttons]


def test_active_plan_card_offers_refresh_and_back_only(monkeypatch):
    text, labels, callbacks = show_card(monkeypatch, pos(), [quote()])
    assert labels == ["🔄 تحديث السعر", "⬅️ رجوع"]
    for action in PANEL_ACTIONS:
        assert not any(action in label for label in labels), action
    # The press is the panel's own refresh callback: a read-only re-render.
    panel_refresh = analyst_control_panel_keyboard(pos()).inline_keyboard[0][0]
    assert callbacks[0] == panel_refresh.callback_data
    assert "47,909.90" in text
    assert "المصدر: Binance USD-M Futures" in text


def test_refresh_press_rerenders_plan_card_with_updated_price(monkeypatch):
    first, labels, _ = show_card(monkeypatch, pos(), [quote("47909.90")])
    second, labels2, _ = show_card(monkeypatch, pos(), [quote("47812.80")])
    assert "47,909.90" in first and "47,812.80" in second
    assert labels == labels2 == ["🔄 تحديث السعر", "⬅️ رجوع"]


def test_watchlist_plan_card_offers_refresh_only(monkeypatch):
    _, labels, _ = show_card(
        monkeypatch, pos(status="PENDING", unified_status="WATCHLIST"), [quote()])
    assert labels == ["🔄 تحديث السعر", "⬅️ رجوع"]


def test_closed_plan_card_keeps_back_only(monkeypatch):
    _, labels, _ = show_card(
        monkeypatch,
        pos(status="CLOSED", unified_status="CLOSED",
            closed_at=datetime(2026, 12, 29, tzinfo=timezone.utc)),
        [quote()])
    assert labels == ["⬅️ رجوع"]


def test_non_plan_card_keeps_full_analyst_panel(monkeypatch):
    text, labels, _ = show_card(
        monkeypatch, pos(native_order_kind=None), [quote()])
    assert labels[0] == "🔄 تحديث السعر"
    for action in PANEL_ACTIONS:
        assert any(action in label for label in labels), action
    assert labels[-1] == "⬅️ رجوع"
    assert "المصدر: Binance USD-M Futures" in text


def test_spot_timed_quote_fills_card_and_names_binance_spot():
    spot = pos(market="Spot", side="LONG")
    text = asyncio.run(build_trade_card_text(
        spot, "cg_test_lab_540_bot",
        observed_quote=quote("47909.90", market="Spot",
                             source="BINANCE_SPOT_AGGTRADE")))
    assert "47,909.90" in text
    assert "المصدر: Binance Spot" in text


def test_wrong_venue_source_never_fills_card():
    # A Futures REST source cannot prove a Spot card's price, and the
    # Spot aggTrade print cannot prove a Futures card's.
    spot = pos(market="Spot")
    text = asyncio.run(build_trade_card_text(
        spot, "cg_test_lab_540_bot",
        observed_quote=quote(market="Spot", source="BINANCE_REST")))
    assert "47,909.90" not in text
    futures = pos()
    text = asyncio.run(build_trade_card_text(
        futures, "cg_test_lab_540_bot",
        observed_quote=quote(market="Futures", source="BINANCE_SPOT_AGGTRADE")))
    assert "47,909.90" not in text


def test_stamp_invents_no_venue_without_recorded_source():
    rec = NS(market="Futures", live_price_observed_at=datetime.now(timezone.utc))
    stamp = _live_price_observed_stamp(rec)
    assert "رُصد" in stamp
    assert "المصدر" not in stamp
    assert "Binance" not in stamp
