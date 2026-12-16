"""The typed analyst preview takes market and order type from explicit source fields."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services.signal_text_facts import explicit_market_and_order_type
from capitalguard.interfaces.telegram import text_signal_handler as tsh


@pytest.mark.parametrize('text, expected', [
    ('BTCUSDT LONG Spot BREAKOUT', ('Spot', 'BREAKOUT')),
    ('BTCUSDT LONG Spot BREAKOUT | Entry: 43898 | Stop: 43410 | TP1: 43960@50% | TP2: 44442@50%', ('Spot', 'BREAKOUT')),
    ('BTCUSDT Spot | LONG | BREAKOUT\nEntry: 43898', ('Spot', 'BREAKOUT')),
    ('BTCUSDT Spot ｜ LONG ｜ BREAKOUT', ('Spot', 'BREAKOUT')),
    ('Market: Spot | Order type: BREAKOUT', ('Spot', 'BREAKOUT')),
    ('BTCUSDT LONG Spot BREAKOUT | Market: Futures | Order: LIMIT', (None, None)),
    ('Notes: something | Spot | BREAKOUT', (None, None)),
    ('Notes: something | Market: Spot | Order: BREAKOUT', (None, None)),
    ('Spot STOP_MARKET', ('Spot', 'STOP_MARKET')),
    ('Market: Spot\nOrder type: stop market', ('Spot', 'STOP_MARKET')),
    ('market: Spot\norder_type: stop-market', ('Spot', 'STOP_MARKET')),
    ('السوق: سبوت\nنوع الطلب: ستوب ماركت', ('Spot', 'STOP_MARKET')),
    ('Futures LIMIT', ('Futures', 'LIMIT')),
    ('Spot MARKET', ('Spot', 'MARKET')),
    ('Market: Futures', ('Futures', None)),
    ('STOP_MARKET', (None, 'STOP_MARKET')),
    ('Market: Spot\nMarket: Futures\nOrder type: LIMIT', (None, 'LIMIT')),
    ('Spot LIMIT\nOrder: BREAKOUT', ('Spot', None)),
    ('Spot\nLIMIT\nSTOP_MARKET', ('Spot', None)),
    ('BTCUSDT LONG\nEntry: 44260\nStop: 44040', (None, None)),
    ('BTCUSDT LONG\nNotes: no BREAKOUT, wait for the market', (None, None)),
    ('Market: not Spot\nOrder: not MARKET', (None, None)),
])
def test_explicit_fields_only(text, expected):
    assert explicit_market_and_order_type(text) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('header, expected', [
    ('BTCUSDT LONG Spot BREAKOUT', ('Spot', 'BREAKOUT')),
    ('BTCUSDT LONG Spot STOP_MARKET', ('Spot', 'STOP_MARKET')),
    ('BTCUSDT LONG', (None, None)),
])
async def test_creation_preview_uses_source_not_reader_defaults(monkeypatch, header, expected):
    reader = AsyncMock(return_value=SimpleNamespace(stage='READ', data={
        'asset': 'BTCUSDT', 'side': 'LONG', 'entry': '44260', 'stop_loss': '44040',
        'targets': [{'price': '44320', 'close_percent': 50.0}],
        'market': 'Futures', 'order_type': 'MARKET',
    }))
    monkeypatch.setattr(tsh, 'read_signal_text', reader)
    text = header + '\nEntry: 44260\nStop: 44040\nTargets: 44320@50'
    preview = await tsh.build_preview_from_text(text, 9100777, 1, None)
    reader.assert_awaited_once_with(text, 9100777)
    assert (preview['market'], preview['order_type']) == expected
    if expected[0]:
        assert f'السوق: <b>{expected[0]}</b>' in tsh.render_preview_card(preview)
        assert f'نوع الطلب: <b>{expected[1]}</b>' in tsh.render_preview_card(preview)
        assert tsh.seed_draft_from_preview(preview)['order_type'] == expected[1]
