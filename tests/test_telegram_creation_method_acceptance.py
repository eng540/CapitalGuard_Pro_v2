"""Registered Telegram acceptance for the three numeric authoring entry methods.

The fixture shares the isolated Telegram transport and real signed Core/outbox
setup from the independent pasted-signal acceptance test. That path is unchanged.
"""
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from capitalguard.infrastructure.db.models import PublicationDelivery, Recommendation
from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
from capitalguard.interfaces.telegram import conversation_handlers as creation
from capitalguard.interfaces.telegram import text_signal_handler as text_signal
from capitalguard.interfaces.telegram.keyboards import VISUAL_CREATOR_ENTRY_TEXT
from tests.test_assigned_analyst_text_creation import CHANNELS, assert_not_published, harness


QUICK = "BTCUSDT LONG 100 95 110@100"
STRUCTURED = "Asset: BTCUSDT\nSide: LONG\nMarket: Spot\nEntry: 100\nSL: 95\nTPs: 110@100\nNotes: Fixture"


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["owner", "assigned"])
@pytest.mark.parametrize("entrance,method,market,order_type", [
    (VISUAL_CREATOR_ENTRY_TEXT, "interactive", "Futures", "LIMIT"),
    ("/newrec", "interactive", "Futures", "STOP_MARKET"),
    ("/newrec", "interactive", "Futures", "MARKET"),
    ("/newrec", "editor", "Spot", "LIMIT"),
    ("/editor", None, "Spot", "LIMIT"),
    ("/newrec", "quick", "Futures", "LIMIT"),
    ("/rec", None, "Futures", "LIMIT"),
])
async def test_numeric_creation_entrances_use_the_same_signed_review_and_outbox(
    monkeypatch, db_session, role, entrance, method, market, order_type,
):
    tg, actor, reader, activate, notifier = harness(monkeypatch, db_session, role)
    get_service = creation.get_service
    symbols = Mock(return_value=True)
    monkeypatch.setattr(creation, "get_service", lambda ctx, name, cls:
                       SimpleNamespace(is_valid_symbol=symbols) if name == "market_data_service"
                       else get_service(ctx, name, cls))
    writer = get_service(None, "creation_service", None)
    if order_type == "STOP_MARKET":
        # Stage 5: a LONG STOP_MARKET entry (100) must still be ahead of
        # the live price; the harness default (102) is the LIMIT side.
        writer.price_service.get_cached_price = AsyncMock(return_value=98.0)
    is_market = order_type == "MARKET"
    if is_market:
        writer.price_service.get_timed_futures_quote = AsyncMock(return_value=None)
        writer.alert_service = SimpleNamespace(observed_card_quote=Mock(side_effect=lambda asset, venue:
            CardObservedQuote(asset, venue, "BINANCE_WS", Decimal("104"), datetime.now(timezone.utc))))
    async with tg.app:
        await tg.text(entrance)
        if method:
            await tg.press(f"method_{method}")
        if method == "interactive":
            await tg.text("BTCUSDT")
            symbols.assert_called_once_with("BTCUSDT", market)
            await tg.press("side_LONG")
            await tg.press(f"type_{order_type}")
            await tg.text("95 110@100" if is_market else "100 95 110@100")
        else:
            await tg.text(STRUCTURED if method == "editor" or entrance == "/editor" else QUICK)

        preview = tg.app.user_data[tg.chat.id][text_signal.PREVIEW_KEY]
        assert (preview["asset"], preview["market"].casefold(), preview["order_type"]) == ("BTCUSDT", market.casefold(), order_type)
        assert preview["entry"] is None if is_market else Decimal(str(preview["entry"])) == Decimal("100")
        assert "لن يُنشر شيء قبل اعتمادك" in tg.last_text()
        reader.assert_not_awaited()
        assert_not_published(db_session, activate, notifier)
        await tg.press("txtrec:ok")
        draft = tg.app.user_data[tg.chat.id][creation.DRAFT_KEY]
        review_key = creation._MARKET_REVIEW_KEY if is_market else creation._FIXED_REVIEW_KEY
        review = draft[review_key]
        old_revision = review["revision"]
        assert review["preview_token"] and review["preview"]["order_type"] == order_type
        assert review["preview"]["market"] == market
        if is_market:
            assert Decimal(review["preview"]["entry"]) == Decimal("104")
        assert_not_published(db_session, activate, notifier)
        await tg.press("rec:choose_channels")
        await tg.press("pub:toggle", channel_id=CHANNELS[1])
        await tg.press("pub:cf")
        assert draft[review_key]["revision"] != old_revision
        assert draft["target_channel_ids"] == {CHANNELS[0]}
        assert_not_published(db_session, activate, notifier)
        await tg.press("rec:publish")
        assert "اعتُمدت التوصية وحُفظت" in tg.last_text()
        record = db_session.scalars(select(Recommendation)).one()
        delivery = db_session.scalars(select(PublicationDelivery)).one()
        assert (record.analyst_id, record.order_type.value, record.entry) == (actor.id, order_type, Decimal("104" if is_market else "100"))
        assert record.market == market
        assert (delivery.recommendation_id, delivery.telegram_channel_id, delivery.status) == (record.id, CHANNELS[0], "PENDING")
        activate.assert_called_once()
        notifier.post_to_channel.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("entrance", [VISUAL_CREATOR_ENTRY_TEXT, "/newrec", "/editor", "/rec"])
async def test_trader_cannot_open_an_authoring_entrance(monkeypatch, db_session, entrance):
    tg, _, reader, activate, notifier = harness(monkeypatch, db_session, "trader")
    async with tg.app:
        await tg.text(entrance)
        assert "هذا الأمر للمحللين، وحسابك متداول" in tg.last_text()
        assert creation.DRAFT_KEY not in tg.app.user_data[tg.chat.id]
        assert text_signal.PREVIEW_KEY not in tg.app.user_data[tg.chat.id]
        reader.assert_not_awaited()
        assert_not_published(db_session, activate, notifier)
