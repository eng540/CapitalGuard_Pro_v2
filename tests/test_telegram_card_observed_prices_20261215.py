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
    assert 'السعر المرصود: ⚪ غير متاح' in card and '0.00%' not in card
    assert 'سعر الدخول: <code>100.000</code>' in card


@pytest.mark.asyncio
async def test_closed_without_proved_exit_never_formats_zero_as_price(monkeypatch):
    read = AsyncMock(return_value=122)
    monkeypatch.setattr(ui, 'get_live_price', read)
    for missing in (None, Decimal(0)):
        rec = _rec(status='CLOSED', exit_price=missing, events=[], live_price=None)
        card = await ui.build_trade_card_text(rec, 'Bot', raise_on_error=True)
        assert 'أُغلقت' in card and 'أُلغيت قبل التفعيل' not in card
        assert 'سعر الخروج: ⚪ غير متاح' in card and '0.00000' not in card
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_prices_and_confirmed_cancellation_keep_their_own_labels(monkeypatch):
    read = AsyncMock(return_value=92)
    monkeypatch.setattr(ui, 'get_live_price', read)
    observed = ui.CardObservedQuote('BTCUSDT', 'Spot', 'BINANCE_WS', Decimal('92'), datetime.now(timezone.utc))
    priced = await ui.build_trade_card_text(_rec(market='Spot'), 'Bot', observed_quote=observed)
    exit_found = await ui.build_trade_card_text(_rec(status='CLOSED', exit_price=Decimal('92')), 'Bot')
    cancelled = await ui.build_trade_card_text(_rec(status='CLOSED', exit_price=None,
                    events=[SimpleNamespace(event_type='PENDING_CANCELLED')]), 'Bot')
    assert 'السعر المرصود: <code>92.000</code>' in priced and 'حية' in priced
    assert 'سعر الخروج: <code>92.000</code>' in exit_found
    assert 'أُلغيت قبل التفعيل' in cancelled and 'سعر الخروج:' not in cancelled
    read.assert_not_awaited()


def test_event_clock_names_the_time_standard_without_guessing_naive_times():
    event = SimpleNamespace(event_type='SL_HIT', event_timestamp=datetime(2026, 12, 15, 11, 15,
                            tzinfo=timezone(timedelta(hours=3))))
    assert '08:15 UTC' in ui._build_clean_timeline(_rec(events=[event]))
    event.event_timestamp = event.event_timestamp.replace(tzinfo=None)
    assert '11:15 (المنطقة الزمنية غير متاحة)' in ui._build_clean_timeline(_rec(events=[event]))


@pytest.mark.asyncio
async def test_untagged_prefill_and_unknown_market_cannot_supply_a_live_quote(monkeypatch):
    read = AsyncMock(return_value=None)
    monkeypatch.setattr(ui, 'get_live_price', read)
    known = await ui.build_trade_card_text(_rec(market='SPOT', live_price=999), 'Bot')
    read.assert_not_awaited()
    unknown = await ui.build_trade_card_text(_rec(market='UNPROVEN', live_price=999), 'Bot')
    assert read.await_count == 0
    assert all('السعر المرصود: ⚪ غير متاح' in card and '999' not in card for card in (known, unknown))


def test_mapping_targets_show_persisted_prices_and_string_percent_without_inventing_missing_share():
    targets = SimpleNamespace(values=[{'price':'110', 'close_percent':'25.5'}, {'price':'120', 'close_percent':None}])
    text = ui._build_targets_block(_rec(targets=targets))
    assert 'TP1: 110.000 · الحصة 25.5%' in text
    assert 'TP2: 120.000' in text and 'الحصة 0%' not in text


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
    rec = _rec(market=market)
    assert 'السعر المرصود: ⚪ غير متاح' in await ui.build_trade_card_text(rec, 'Bot', observed_quote=quote)
    assert 'رُصد السعر' not in await ui.build_trade_card_text(rec, 'Bot', is_initial_publish=True, observed_quote=quote)
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_client_to_real_notifier_paths_are_venue_isolated_and_do_not_fetch(monkeypatch):
    import asyncio
    from capitalguard.infrastructure.sched import price_streamer as ps
    from capitalguard.boot import build_services
    from capitalguard.application.services.price_service import PriceService
    from capitalguard.infrastructure.notify.telegram import TelegramNotifier

    monkeypatch.setattr(ps, 'spot_feed_enabled', lambda: True)
    provider = AsyncMock(side_effect=AssertionError('no extra provider activity'))
    monkeypatch.setattr(PriceService, 'get_cached_price', provider)
    monkeypatch.setattr(ui, 'get_live_price', provider)
    streamer = ps.PriceStreamer(asyncio.Queue(), None)
    async def register(real_client, callback):
        real_client.handler = callback
    for client in (streamer.client, streamer.spot_client):
        monkeypatch.setattr(client, 'start', lambda callback, client=client: register(client, callback))
    monkeypatch.setattr(streamer, '_startup_sequence', AsyncMock())
    streamer.start(asyncio.get_running_loop())
    try:
        await asyncio.sleep(0)
        monkeypatch.setattr(TelegramNotifier, '_init_bot_info', AsyncMock())
        services = build_services()
        notifier = services['notifier']
        alert = services['alert_service']
        assert services['publication_outbox_service'].notifier is notifier
        assert notifier.card_quote_reader.__self__ is alert
        notifier._bot_username = 'TestBot'
        notifier._send_text = AsyncMock(return_value=(-301, 42))
        notifier._edit_text = AsyncMock(return_value=True)
        spot, futures = _rec(market='Spot'), _rec(market='Futures')
        stamp = int(datetime.now(timezone.utc).timestamp() * 1000)
        assert await notifier.edit_recommendation_card_by_ids(-301, 42, spot)
        # Face 2k: no observed/current price on the channel card at all.
        assert 'السعر المرصود' not in notifier._edit_text.await_args.args[2]
        alert.streamer = streamer
        native_tick = dict(symbol='BTCUSDT', price='92', venue_ts=stamp, replay=False)
        await streamer.client._emit(dict(native_tick, price='97'))
        await streamer.spot_client._emit(native_tick)
        await streamer.spot_client._emit(dict(native_tick, price='99', replay=True))
        await streamer.spot_client._emit(dict(native_tick, price='99', venue_ts=None))
        await streamer.spot_client._emit(dict(native_tick, price='99', venue_ts=stamp-12000))
        await streamer.spot_client._emit(dict(native_tick, price='99', venue_ts=stamp+12000))
        await streamer.spot_client._emit(dict(native_tick, price='99', venue_ts=stamp-1))
        await streamer.spot_client._emit(dict(native_tick, price='87', symbol='ETHUSDT'))
        assert await notifier.post_to_channel(-301, spot) == (-301, 42)
        assert 'السعر المرصود' not in notifier._send_text.await_args.args[1]
        assert await notifier.edit_recommendation_card_by_ids(-301, 42, spot)
        assert 'السعر المرصود' not in notifier._edit_text.await_args.args[2]
        assert await notifier.edit_recommendation_card_by_ids(-301, 42, futures)
        assert 'السعر المرصود' not in notifier._edit_text.await_args.args[2]
        assert await notifier.edit_recommendation_card_by_ids(-301, 42, _rec(market=None))
        assert 'السعر المرصود' not in notifier._edit_text.await_args.args[2]
        await streamer.spot_client._emit({'control': 'resync_start', 'symbol': 'BTCUSDT'})
        await streamer.spot_client._emit(dict(native_tick, replay=True))
        assert await notifier.post_to_channel(-301, spot) == (-301, 42)
        assert 'السعر المرصود' not in notifier._send_text.await_args.args[1]
        assert await notifier.edit_recommendation_card_by_ids(-301, 42, spot)
        assert 'السعر المرصود' not in notifier._edit_text.await_args.args[2]
        assert await notifier.edit_recommendation_card_by_ids(-301, 42, futures)
        assert 'السعر المرصود' not in notifier._edit_text.await_args.args[2]
        assert streamer.price_queue.qsize() == 10  # display observer did not suppress routing
        provider.assert_not_awaited()
    finally:
        streamer.stop()


def test_memory_cap_evicts_oldest_and_rejects_mismatched_symbol_or_market():
    from capitalguard.infrastructure.market.card_quotes import StreamCardQuotes

    quotes = StreamCardQuotes()
    quotes.MAX_KEYS = 2
    stamp = int(datetime.now(timezone.utc).timestamp() * 1000)
    tick = dict(price='12', venue_ts=stamp, replay=False)
    quotes.observe('Spot', dict(tick, symbol='BTCUSDT'))
    quotes.observe('Futures', dict(tick, symbol='BTCUSDT'))
    quotes.observe('Spot', dict(tick, symbol='ETHUSDT'))
    assert quotes.get('BTCUSDT', 'Spot') is None
    assert quotes.get('BTCUSDT', None) is None
    assert quotes.get('BTCUSDT', 'Futures').symbol == 'BTCUSDT'
    assert quotes.get('ETHUSDT', 'Spot').symbol == 'ETHUSDT'


@pytest.mark.asyncio
async def test_live_card_names_the_observation_time_of_its_price():
    observed_at = datetime.now(timezone.utc) - timedelta(seconds=3)
    quote = ui.CardObservedQuote('BTCUSDT', 'Futures', 'BINANCE_WS', Decimal('101'), observed_at)
    card = await ui.build_trade_card_text(_rec(market='Futures', live_price=None), 'Bot', observed_quote=quote)
    assert 'السعر المرصود: <code>101.000</code>' in card
    assert f"رُصد {observed_at.strftime('%H:%M:%S UTC')}" in card


@pytest.mark.asyncio
async def test_card_without_a_valid_quote_shows_unavailable_without_a_fabricated_time():
    card = await ui.build_trade_card_text(_rec(market='Futures', live_price=None), 'Bot', observed_quote=None)
    assert 'السعر المرصود: ⚪ غير متاح' in card and 'رُصد' not in card


def test_plan_dashboard_names_the_observation_time_and_never_guesses_a_naive_one():
    aware = datetime.now(timezone.utc)
    rec = _rec(live_price=101.0, live_price_observed_at=aware)
    line = ui._build_plan_status_dashboard(rec, None)
    assert f"رُصد {aware.strftime('%H:%M:%S UTC')}" in line
    naive = _rec(live_price=101.0, live_price_observed_at=datetime(2026, 12, 16, 5, 0, 0))
    assert 'رُصد' not in ui._build_plan_status_dashboard(naive, None)


@pytest.mark.asyncio
async def test_invalidated_pending_rec_is_not_shown_as_a_closed_trade():
    invalidated = _rec(status='CLOSED', exit_price=None,
                       events=[SimpleNamespace(event_type='INVALIDATED')])
    card = await ui.build_trade_card_text(invalidated, 'Bot')
    assert 'أُلغيت قبل التفعيل' in card
    assert 'أُغلقت' not in card and 'سعر الخروج:' not in card and 'النتيجة:' not in card


def test_plan_dashboard_marks_invalidation_as_cancelled_before_activation():
    rec = _rec(status='CLOSED', live_price=None,
               events=[SimpleNamespace(event_type='INVALIDATED')])
    line = ui._build_plan_status_dashboard(rec, None)
    assert 'أُلغيت قبل التفعيل' in line and 'أُغلقت' not in line


@pytest.mark.asyncio
async def test_pending_cancelled_keeps_its_existing_label():
    cancelled = await ui.build_trade_card_text(_rec(status='CLOSED', exit_price=None,
                    events=[SimpleNamespace(event_type='PENDING_CANCELLED')]), 'Bot')
    assert 'أُلغيت قبل التفعيل' in cancelled and 'سعر الخروج:' not in cancelled


@pytest.mark.asyncio
async def test_invalidated_but_finally_closed_trade_keeps_its_result():
    closed = _rec(status='CLOSED', exit_price=Decimal('92'), events=[
        SimpleNamespace(event_type='INVALIDATED'),
        SimpleNamespace(event_type='FINAL_CLOSE', event_data={'price': 92.0, 'reason': 'SL_HIT', 'mode': 'LEGACY'}),
    ])
    card = await ui.build_trade_card_text(closed, 'Bot')
    assert 'أُغلقت' in card and 'أُلغيت قبل التفعيل' not in card
    assert 'سعر الخروج: <code>92.000</code>' in card


def test_invalidation_with_activation_or_exit_price_is_never_mislabeled():
    for events in ([SimpleNamespace(event_type='INVALIDATED'), SimpleNamespace(event_type='ACTIVATED')],
                   [SimpleNamespace(event_type='INVALIDATED')]):
        rec = _rec(status='CLOSED', exit_price=Decimal('92'), events=events)
        assert ui._terminated_before_entry(rec) is False
