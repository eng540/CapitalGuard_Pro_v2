"""P0 live defect 2026-12-22: pasted LONG with stated Futures/leverage lost both.

Live on the bot: "BTCUSDT شراء LONG العقود الآجلة Futures" previewed with
market "—" and asked to choose; "بيع SHORT رافعة 10x" previewed leverage "—".
Owner correction 2026-12-27: the AI reading is the record for market (the
deterministic selector no longer installs or nulls it); a stated leverage
the reader dropped is still filled as source evidence and proves Futures
by the owner's clue rule when the reading left the market unstated.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services.signal_text_facts import (
    explicit_market_and_order_type, stated_leverage)
from capitalguard.interfaces.telegram import text_signal_handler as tsh


@pytest.mark.parametrize('text, expected', [
    ('BTCUSDT شراء LONG العقود الآجلة Futures\nالدخول: 88000', ('Futures', None)),
    ('BTCUSDT شراء LONG فوري Spot\nالدخول: 88000', ('Spot', None)),
    ('BTCUSDT LONG\nالسوق: العقود الآجلة Futures', ('Futures', None)),
    ('BTCUSDT LONG\nالسوق: فوري Spot', ('Spot', None)),
    ('BTCUSDT LONG Spot Futures', (None, None)),
    ('BTCUSDT LONG\nNotes: futures look strong', (None, None)),
    ('تحليل السوق: العقود الآجلة Futures قوية', (None, None)),
    # Reviewer blocker 15066: a negated market in the headline is not stated.
    ('BTCUSDT LONG not Futures', (None, None)),
    ('BTCUSDT شراء LONG ليس فيوتشر', (None, None)),
    ('BTCUSDT شراء LONG ليس في العقود الآجلة', (None, None)),
    ('BTCUSDT LONG Spot not Futures', ('Spot', None)),
    ('BTCUSDT LONG not Spot, Futures', ('Futures', None)),
    ('BTCUSDT LONG\nالسوق: ليس العقود الآجلة Futures', (None, None)),
    # Reviewer blocker 15068: bilingual pair in the headline is one phrase.
    ('BTCUSDT شراء LONG ليس في العقود الآجلة Futures', (None, None)),
    ('BTCUSDT شراء LONG ليس فوري Spot', (None, None)),
    ('BTCUSDT شراء LONG العقود الآجلة Futures ليس فوري Spot', ('Futures', None)),
    # Reviewer blocker 15073: pair joined by separator type, not length.
    ('BTCUSDT شراء LONG ليس في العقود الآجلة   Futures', (None, None)),
    ('BTCUSDT شراء LONG ليس في العقود الآجلة / Futures', (None, None)),
    ('BTCUSDT شراء LONG ليس فوري  /  Spot', (None, None)),
])
def test_headline_and_label_market_words(text, expected):
    assert explicit_market_and_order_type(text) == expected


@pytest.mark.parametrize('text, expected', [
    ('BTCUSDT بيع SHORT رافعة 10x', '10'),
    ('BTCUSDT شراء LONG رافعة 10x\nالدخول: 88000', '10'),
    ('ENA Long\nLev - 5x', '5'),
    ('BTCUSDT LONG 20x', '20'),
    ('Btc Short\nLev - 10-20x (As per your Risk Management)', None),
    ('BTCUSDT LONG\nvolume up 2x today', None),
    ('BTCUSDT LONG', None),
])
def test_stated_leverage(text, expected):
    assert stated_leverage(text) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('header', [
    'BTCUSDT شراء LONG العقود الآجلة Futures',
    'BTCUSDT شراء LONG رافعة 10x',
])
async def test_preview_keeps_stated_market_and_leverage(monkeypatch, header):
    reader = AsyncMock(return_value=SimpleNamespace(stage='READ', data={
        'asset': 'BTCUSDT', 'side': 'LONG', 'entry': '88000', 'stop_loss': '86800',
        'targets': [{'price': '90000', 'close_percent': 50.0},
                    {'price': '92000', 'close_percent': 50.0}],
        # The AI read the stated Futures in the first header; in the leverage
        # header it left market/leverage unstated and the clue rules apply.
        'market': 'FUTURES' if 'Futures' in header else None, 'leverage': None,
    }))
    monkeypatch.setattr(tsh, 'read_signal_text', reader)
    text = header + '\nالدخول: 88000\nوقف الخسارة: 86800\nالهدف 1 TP1: 90000 (50%)\nالهدف 2 TP2: 92000 (50%)'
    preview = await tsh.build_preview_from_text(text, 9100777, 1, None)
    assert preview['market'] == 'Futures'
    assert 'اختر السوق' not in ' '.join(tsh.preview_blockers(preview))
    if 'رافعة' in header:
        assert str(preview['leverage']) == '10'
