"""A standalone market label line without a colon states the market.

Owner text 2026-12-27: "🪙 السوق Spot." was not recognised, so the explicit
selector replaced the reader's correct Spot with None and the preview asked
to choose a market. Owner correction the same day: the AI alone interprets
and its reading is the record — the deterministic selector no longer writes,
replaces or nulls market/order_type (it remains only the reader-input
template gate, unit-tested below). Prose/negation/conflict are the AI's to
read; the engine only refuses a proven logical conflict.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services.signal_text_facts import explicit_market_and_order_type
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


@pytest.mark.parametrize('text, expected', [
    # The owner's literal text: asset, side and market on separate lines.
    (OWNER_TEXT, ('Spot', None)),
    ('السوق Spot.', ('Spot', None)),
    ('🪙 السوق Spot.', ('Spot', None)),
    ('🪙 السوق: Spot.', ('Spot', None)),
    ('السوق فوري', ('Spot', None)),
    ('السوق الفوري', ('Spot', None)),
    ('سوق سبوت', ('Spot', None)),
    ('Market Spot', ('Spot', None)),
    ('السوق فوري Spot', ('Spot', None)),
    ('- السوق Spot', ('Spot', None)),
    ('السوق - Spot', ('Spot', None)),
    ('BTCUSDT LONG\nالسوق Spot', ('Spot', None)),
    ('السوق Spot | Order: LIMIT', ('Spot', 'LIMIT')),
    ('market futures', ('Futures', None)),
    ('السوق Futures!', ('Futures', None)),
    ('السوق العقود الآجلة', ('Futures', None)),
    ('السوق العقود الآجلة Futures', ('Futures', None)),
    # Prose, negation, conflict and non-label lines stay rejected.
    ('أرى أن السوق Spot مناسب الآن', (None, None)),
    ('السوق Spot مناسب للشراء', (None, None)),
    ('السوق ليس Spot', (None, None)),
    ('ليس السوق Spot', (None, None)),
    ('Market not Spot', (None, None)),
    ('السوق Spot ليس', (None, None)),
    ('السوق Spot Futures', (None, None)),
    ('السوق Spot\nالسوق Futures', (None, None)),
    ('السوق Spot\nMarket: Futures', (None, None)),
    ('ننتظر السوق', (None, None)),
    ('السوق', (None, None)),
    ('Spot trading is risky', (None, None)),
    ('السوق Spot؟ نعم', (None, None)),
    ('Entry Spot', (None, None)),
    ('السوق Spot 50000', (None, None)),
    ('Notes: السوق Spot', (None, None)),
    ('BTCUSDT LONG\nNotes: spot looks good', (None, None)),
])
def test_standalone_market_label_line(text, expected):
    assert explicit_market_and_order_type(text) == expected


def _reader(monkeypatch):
    # Present price 49400: near the live BTC market (~49.4k) on 2026-12-27,
    # so the owner's levels (stop 49,000, targets 50,000/50,500) are realistic.
    monkeypatch.setattr(tsh, 'read_signal_text', AsyncMock(return_value=SimpleNamespace(
        stage='READ', data={
            'asset': 'BTCUSDT', 'side': 'LONG', 'entry_kind': 'MARKET',
            'market': 'Spot', 'stop_loss': '49000',
            'targets': [{'price': '50000', 'close_percent': 50.0},
                        {'price': '50500', 'close_percent': 50.0}],
        })))
    monkeypatch.setattr(tsh, '_resolve_market_entry', AsyncMock(return_value={
        'price': '49400', 'source': 'test-candle', 'asset': 'BTCUSDT',
        'market': 'Spot', 'at': '2026-12-27T16:30:00+03:00',
    }))


@pytest.mark.asyncio
async def test_owner_text_preview_is_spot_market_without_market_blocker(monkeypatch):
    _reader(monkeypatch)
    preview = await tsh.build_preview_from_text(OWNER_TEXT, 9100777, 1, None)
    assert preview['market'] == 'Spot'
    assert preview['order_type'] == 'MARKET'
    assert str(preview['entry']) == '49400'
    assert 'اختر السوق (Futures أو Spot)' not in tsh.preview_blockers(preview)
    assert tsh.preview_blockers(preview) == []


@pytest.mark.asyncio
async def test_reader_market_in_prose_is_the_record_not_nulled(monkeypatch):
    # The AI read Spot from prose: its reading stands; no selector nulls it.
    _reader(monkeypatch)
    prose = OWNER_TEXT.replace('🪙 السوق Spot.', 'أرى أن السوق Spot مناسب الآن')
    preview = await tsh.build_preview_from_text(prose, 9100777, 1, None)
    assert preview['market'] == 'Spot'
    assert preview['order_type'] == 'MARKET'
    assert 'اختر السوق (Futures أو Spot)' not in tsh.preview_blockers(preview)
