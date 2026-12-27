"""The market stated in the text is the only candle market requested.

Live proof 2026-12-27 17:15-17:17 Aden, owner's literal text below: preview
was Spot/MARKET yet blocked with "current market price contradicts the
written levels" although the price sat between stop and target, because
market_entry_price tried FUTURES then SPOT ignoring the stated market and
the conflict check then compared a Futures candle against a Spot text.
Present price used here: 49,800 BTCUSDT, near Binance Spot ~49.8k at
17:15 Aden that day, so stop 49,000 / targets 50,000-50,500 are realistic.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.infrastructure.market import historical_ohlcv_provider as provider_mod
from capitalguard.interfaces.telegram import historical_forwarding_handler as h
from capitalguard.interfaces.telegram import text_signal_handler as tsh

OWNER_TEXT = (
    'BTCUSDT\n'
    '📈 LONG\n'
    '🪙 السوق Spot.\n'
    'Entry دخول فوري\n'
    'TP1 50000 Close 50%\n'
    'TP2 50500 Close 50%\n'
    'SL 49,000'
)
POST_TIME = datetime(2026, 12, 27, 14, 15, tzinfo=timezone.utc)  # 17:15 Aden
PRICE = Decimal('49800')


class _Provider:
    """Records every candle market requested; behaviour per market."""

    def __init__(self, behaviour):
        self.behaviour = behaviour  # market -> 'candle' | 'empty' | 'raise'
        self.requested = []

    def fetch_with_coverage(self, *, asset, market, interval, start, end, limit):
        self.requested.append(market)
        action = self.behaviour.get(market, 'empty')
        if isinstance(action, list):  # sequence across retries
            action = action.pop(0) if len(action) > 1 else action[0]
        if action == 'raise':
            raise RuntimeError('candle unavailable')
        if action == 'candle':
            candle = SimpleNamespace(open_time=start, open=PRICE)
            return [candle], 'test-endpoint', None
        return [], 'test-endpoint', None


def _install(monkeypatch, behaviour):
    provider = _Provider(behaviour)
    monkeypatch.setattr(provider_mod, 'BinanceHistoricalOhlcvProvider', lambda: provider)
    return provider


@pytest.mark.asyncio
async def test_owner_text_preview_requests_spot_candle_only_and_has_no_conflict(monkeypatch):
    provider = _install(monkeypatch, {'SPOT': 'candle', 'FUTURES': 'candle'})
    monkeypatch.setattr(tsh, 'read_signal_text', AsyncMock(return_value=SimpleNamespace(
        stage='READ', data={
            'asset': 'BTCUSDT', 'side': 'LONG', 'entry_kind': 'MARKET',
            'market': 'Spot', 'stop_loss': '49000',
            'targets': [{'price': '50000', 'close_percent': 50.0},
                        {'price': '50500', 'close_percent': 50.0}],
        })))
    preview = await tsh.build_preview_from_text(OWNER_TEXT, 9100777, 1, POST_TIME)
    assert provider.requested == ['SPOT']  # Futures candle never requested
    assert preview['market'] == 'Spot'
    assert preview['order_type'] == 'MARKET'
    assert str(preview['entry']) == '49800'
    assert preview['entry_market_source']['market'] == 'SPOT'
    assert not preview.get('entry_market_conflict')
    assert tsh.preview_blockers(preview) == []


def test_stated_market_fetch_failure_is_never_substituted(monkeypatch):
    provider = _install(monkeypatch, {'SPOT': 'raise', 'FUTURES': 'candle'})
    found = asyncio.run(h.market_entry_price(
        OWNER_TEXT, POST_TIME, symbols=['BTCUSDT'], market='Spot'))
    assert found is None  # honest failure, no Futures price in Spot clothing
    assert provider.requested == ['SPOT']


def test_stated_futures_requests_futures_only(monkeypatch):
    provider = _install(monkeypatch, {'SPOT': 'candle', 'FUTURES': 'candle'})
    found = asyncio.run(h.market_entry_price(
        OWNER_TEXT, POST_TIME, symbols=['BTCUSDT'], market='Futures'))
    assert found['market'] == 'FUTURES'
    assert provider.requested == ['FUTURES']


def test_no_stated_market_keeps_historical_futures_then_spot_order(monkeypatch):
    provider = _install(monkeypatch, {'FUTURES': 'empty', 'SPOT': 'candle'})
    found = asyncio.run(h.market_entry_price(OWNER_TEXT, POST_TIME, symbols=['BTCUSDT']))
    assert found['market'] == 'SPOT'
    assert provider.requested == ['FUTURES', 'SPOT']
    provider.requested.clear()
    found = asyncio.run(h.market_entry_price(
        OWNER_TEXT, POST_TIME, symbols=['BTCUSDT'], market=''))
    assert provider.requested == ['FUTURES', 'SPOT']  # empty = not stated


def test_invalid_stated_market_is_refused_without_any_request(monkeypatch):
    provider = _install(monkeypatch, {'FUTURES': 'candle', 'SPOT': 'candle'})
    found = asyncio.run(h.market_entry_price(
        OWNER_TEXT, POST_TIME, symbols=['BTCUSDT'], market='MARGIN'))
    assert found is None
    assert provider.requested == []


def test_waiting_retries_keep_the_stated_market_on_every_try(monkeypatch):
    provider = _install(monkeypatch, {'SPOT': ['empty', 'empty', 'candle'],
                                      'FUTURES': 'candle'})
    recent = datetime.now(timezone.utc)
    found = asyncio.run(h.market_entry_price_waiting(
        OWNER_TEXT, recent, attempts=4, pause=0, symbols=['BTCUSDT'], market='Spot'))
    assert found['market'] == 'SPOT'
    assert provider.requested == ['SPOT', 'SPOT', 'SPOT']


def test_specific_conflict_reason_is_shown_not_hidden_behind_generic_blocker():
    reason = 'سوق الشمعة العقود الآجلة Futures يختلف عن سوق النص فوري Spot'
    preview = {
        'asset': 'BTCUSDT', 'side': 'LONG', 'market': 'Spot',
        'order_type': 'MARKET', 'entry': None, 'stop_loss': '49000',
        'targets': [{'price': '50000', 'close_percent': 50.0},
                    {'price': '50500', 'close_percent': 50.0}],
        'entry_market_conflict': reason,
        'entry_market_source': {'price': '49800', 'asset': 'BTCUSDT',
                                'market': 'FUTURES', 'interval': '1m'},
    }
    blockers = tsh.preview_blockers(preview)
    assert any(reason in b for b in blockers)
    assert reason in tsh.render_preview_card(preview)
