"""Channel cards distinguish stored levels from observed or proven prices."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.interfaces.telegram import ui_texts as ui
from tests.test_ui_texts_html_escape import _rec


@pytest.mark.asyncio
async def test_no_fresh_quote_does_not_display_the_entry_as_live(monkeypatch):
    read = AsyncMock(return_value=None)
    monkeypatch.setattr(ui, 'get_live_price', read)
    card = await ui.build_trade_card_text(_rec(market='Spot', live_price=None), 'Bot', raise_on_error=True)
    read.assert_not_awaited()
    assert 'Price: ⚪ غير متاح' in card and '0.00%' not in card
    assert 'Entry: <code>100.000</code>' in card


@pytest.mark.asyncio
async def test_closed_without_proved_exit_never_formats_zero_as_price(monkeypatch):
    read = AsyncMock(return_value=122)
    monkeypatch.setattr(ui, 'get_live_price', read)
    for missing in (None, Decimal(0)):
        rec = _rec(status='CLOSED', exit_price=missing, events=[], live_price=None)
        card = await ui.build_trade_card_text(rec, 'Bot', raise_on_error=True)
        assert 'TRADE CLOSED' in card and 'CANCELLED BEFORE ACTIVATION' not in card
        assert 'Exit: ⚪ غير متاح' in card and '0.00000' not in card
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_prices_and_confirmed_cancellation_keep_their_own_labels(monkeypatch):
    read = AsyncMock(return_value=92)
    monkeypatch.setattr(ui, 'get_live_price', read)
    observed = ui.CardObservedQuote('BTCUSDT', 'Spot', 'BINANCE_WS', Decimal('92'), datetime.now(timezone.utc))
    priced = await ui.build_trade_card_text(_rec(market='Spot', card_observed_quote=observed), 'Bot')
    exit_found = await ui.build_trade_card_text(_rec(status='CLOSED', exit_price=Decimal('92')), 'Bot')
    cancelled = await ui.build_trade_card_text(_rec(status='CLOSED', exit_price=None,
                    events=[SimpleNamespace(event_type='PENDING_CANCELLED')]), 'Bot')
    assert 'Price: <code>92.000</code>' in priced and 'LIVE' in priced
    assert 'Exit: <code>92.000</code>' in exit_found
    assert 'CANCELLED BEFORE ACTIVATION' in cancelled and 'Exit:' not in cancelled
    read.assert_not_awaited()


def test_event_clock_names_the_time_standard_without_guessing_naive_times():
    event = SimpleNamespace(event_type='SL_HIT', event_timestamp=datetime(2026, 12, 15, 11, 15,
                            tzinfo=timezone(timedelta(hours=3))))
    assert '08:15 UTC' in ui._build_clean_timeline(_rec(events=[event]))
    event.event_timestamp = event.event_timestamp.replace(tzinfo=None)
    assert '11:15 (zone unavailable)' in ui._build_clean_timeline(_rec(events=[event]))


@pytest.mark.asyncio
async def test_untagged_prefill_and_unknown_market_cannot_supply_a_live_quote(monkeypatch):
    read = AsyncMock(return_value=None)
    monkeypatch.setattr(ui, 'get_live_price', read)
    known = await ui.build_trade_card_text(_rec(market='SPOT', live_price=999), 'Bot')
    read.assert_not_awaited()
    unknown = await ui.build_trade_card_text(_rec(market='UNPROVEN', live_price=999), 'Bot')
    assert read.await_count == 0
    assert all('Price: ⚪ غير متاح' in card and '999' not in card for card in (known, unknown))


def test_mapping_targets_show_persisted_prices_and_string_percent_without_inventing_missing_share():
    targets = SimpleNamespace(values=[{'price':'110', 'close_percent':'25.5'}, {'price':'120', 'close_percent':None}])
    text = ui._build_targets_block(_rec(targets=targets))
    assert 'TP1: 110.000 (25.5% allocated)' in text
    assert 'TP2: 120.000' in text and '0% allocated' not in text


@pytest.mark.parametrize('market, source, seconds', [
    ('Futures', 'BINANCE_WS', 0), (None, 'BINANCE_WS', 0),
    ('Spot', 'COINGECKO', 0), ('Spot', 'BINANCE_WS', 11), ('Spot', 'BINANCE_WS', -11),
])
@pytest.mark.asyncio
async def test_invalid_quote_is_unavailable_without_io(monkeypatch, market, source, seconds):
    read = AsyncMock(side_effect=AssertionError('render must not fetch prices'))
    monkeypatch.setattr(ui, 'get_live_price', read)
    quote = ui.CardObservedQuote('BTCUSDT', 'Spot', source, Decimal('88'),
                                 datetime.now(timezone.utc) - timedelta(seconds=seconds))
    rec = _rec(market=market, card_observed_quote=quote)
    assert 'Price: ⚪ غير متاح' in await ui.build_trade_card_text(rec, 'Bot')
    assert 'PRICE OBSERVED' not in await ui.build_trade_card_text(rec, 'Bot', is_initial_publish=True)
    read.assert_not_awaited()
