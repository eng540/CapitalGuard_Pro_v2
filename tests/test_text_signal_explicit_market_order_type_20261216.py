"""Market/order type in the typed preview are the AI reading's fields.

Owner correction 2026-12-27: the deterministic explicit-selector detector
(unit-tested below only as the reader-input template gate) no longer writes,
replaces or nulls market/order_type; the AI alone interprets and its
reading is the record, with clue inference only for fields it left unstated
and engine refusal only for a proven logical conflict.
"""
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
    ('BTCUSDT LONG', (None, 'LIMIT')),
    ('BTCUSDT LONG Spot MARKET', ('Spot', 'MARKET')),
    ('BTCUSDT LONG Spot MARKET\nOrder: LIMIT', ('Spot', None)),
])
async def test_creation_preview_uses_the_ai_reading(monkeypatch, header, expected):
    # A correct AI reading of each header; the preview must carry it exactly
    # (the conflicting-selector header leaves order_type unresolved: the
    # reading returned none and the do-not-guess guard blocks LIMIT).
    reader = AsyncMock(return_value=SimpleNamespace(stage='READ', data={
        'asset': 'BTCUSDT', 'side': 'LONG', 'entry': '44260', 'stop_loss': '44040',
        'targets': [{'price': '44320', 'close_percent': 50.0}],
        'market': expected[0], 'order_type': expected[1] if expected[1] != 'LIMIT' else None,
    }))
    monkeypatch.setattr(tsh, 'read_signal_text', reader)
    text = header + '\nEntry: 44260\nStop: 44040\nTargets: 44320@50'
    preview = await tsh.build_preview_from_text(text, 9100777, 1, None)
    reader.assert_awaited_once_with(text, 9100777)
    assert (preview['market'], preview['order_type']) == expected
    if expected[0] and expected[1]:
        assert f'السوق: <b>{expected[0]}</b>' in tsh.render_preview_card(preview)
        assert f'نوع الطلب: <b>{expected[1]}</b>' in tsh.render_preview_card(preview)
        assert tsh.seed_draft_from_preview(preview)['order_type'] == expected[1]
    if expected[1] == 'LIMIT':
        assert 'LIMIT' in tsh.render_preview_card(preview) and 'اقتُرح' not in tsh.render_preview_card(preview)


@pytest.mark.parametrize('text', [
    'BTCUSDT LONG Spot BREAKOUT | Entry: 100 | Stop: 90 | TP1: 110@50%',
    'BTCUSDT Spot ｜ LONG │ BREAKOUT | Entry: 100 | Stop: 90 | TP1: 110@50%',
    'BTCUSDT LONG Spot BREAKOUT\nEntry: 100\nStop: 90\nTP1: 110@50%',
])
def test_typed_template_has_one_reader_layout_and_separates_unread_entry_numbers(text):
    from capitalguard.application.services.historical_ai_first_adapter import entry_leg_numbers
    from capitalguard.application.services.signal_text_facts import typed_draft_reader_text

    record = {'unread_numbers': ['90', '110']}
    if '|' in text:
        assert entry_leg_numbers(record, text) == {'90', '110'}  # old path incorrectly reads other fields as entry legs
    canonical = typed_draft_reader_text(text)
    assert canonical == 'BTCUSDT LONG Spot BREAKOUT\nEntry: 100\nStop: 90\nTP1: 110@50%'
    assert entry_leg_numbers(record, canonical) == set()
    assert entry_leg_numbers({'unread_numbers': ['100']}, canonical) == {'100'}


@pytest.mark.parametrize('text', [
    'Notes: wait | Spot | BREAKOUT | Entry: 100 | Stop: 90',
    'BTCUSDT LONG Spot BREAKOUT | Entry: 100 | Stop: 90 | Notes: forget it',
    'BTCUSDT LONG Spot BREAKOUT | Entry: 100 || Stop: 90',
])
def test_non_template_text_is_unchanged_for_the_reader(text):
    from capitalguard.application.services.signal_text_facts import typed_draft_reader_text
    assert typed_draft_reader_text(text) == text


@pytest.mark.asyncio
async def test_unreadable_author_text_gets_incomplete_editor_and_logs_reason_only(monkeypatch, caplog):
    import logging
    from capitalguard.interfaces.telegram import historical_forwarding_handler as hf, unrecognized_text as ut
    from capitalguard.infrastructure.db.models import UserType

    text = 'BTCUSDT LONG Spot BREAKOUT | Entry: 321 | Stop: 234 | TP1: 432@50%'
    monkeypatch.setattr(tsh, '_resolve_db_user', lambda *_: SimpleNamespace(id=5, user_type=UserType.ANALYST,is_active=True))
    reader = AsyncMock(return_value=SimpleNamespace(stage=False, failure_class='SINGLE_TRUTH_PENDING'))
    monkeypatch.setattr(tsh, 'read_signal_text', reader)
    history = AsyncMock()
    monkeypatch.setattr(hf, 'direct_historical_forward_handler', history)
    monkeypatch.setattr(ut, '_RATE', {})
    update = SimpleNamespace(update_id=10, effective_user=SimpleNamespace(id=11),
                             message=SimpleNamespace(message_id=12, text=text, date=None))
    context = SimpleNamespace(chat_data={ut.SNAPSHOT_KEY: (10, False)})
    stage=AsyncMock(); monkeypatch.setattr(tsh,'send_creation_preview',stage)
    with caplog.at_level(logging.INFO, logger=tsh.__name__):
        await ut.reply_if_unhandled(update, context)
    reader.assert_awaited_once_with(text.replace(' | ', '\n'), 5)
    history.assert_not_awaited()
    stage.assert_awaited_once(); assert stage.await_args.args[2]["entry"] is None
    assert 'message_id=12 layout=pipe_template result=SINGLE_TRUTH_PENDING' in caplog.text
    assert 'update_id=10 message_id=12 result=PREVIEW_SENT' in caplog.text
    assert 'BTCUSDT' not in caplog.text and '321' not in caplog.text


@pytest.mark.asyncio
async def test_explicit_simple_market_without_entry_supplies_reader_intent_without_numeric_price(monkeypatch):
    raw = 'BTCUSDT LONG\nMarket: Futures\nOrder: MARKET\nStop: 44000\nTP1: 49000@100%'
    canonical = 'BTCUSDT LONG Futures MARKET\nEntry: MARKET\nStop: 44000\nTP1: 49000@100%'
    async def reader(text, _):
        if text != canonical:
            return None
        return SimpleNamespace(stage='READ', data={'asset':'BTCUSDT','side':'LONG','entry_kind':'MARKET',
            'market':'FUTURES','order_type':'MARKET',
            'stop_loss':'44000','targets':[{'price':'49000','close_percent':100}]})
    monkeypatch.setattr(tsh, 'read_signal_text', reader)
    preview = await tsh.build_preview_from_text(raw, 7, 8, None)
    assert preview is not None
    assert (preview['asset'], preview['market'], preview['order_type'], preview['stop_loss']) == ('BTCUSDT','Futures','MARKET','44000')
    assert preview.get('entry') in (None, '')
    assert preview['targets'][0]['price'] == '49000'


@pytest.mark.parametrize('draft', [
    'BTCUSDT LONG Futures MARKET\nEntry: 46000\nStop: 44000\nTP1: 49000@100%',
    'BTCUSDT LONG Futures LIMIT\nStop: 44000\nTP1: 49000@100%',
    'BTCUSDT LONG\nMarket: Futures\nOrder: MARKET\nStop: 44000 on close\nTP1: 49000@100%',
    'BTCUSDT LONG Futures MARKET\nStop: 44000\nTP1: 49000@100%\nNotes: wait for a second signal',
    'BTCUSDT LONG\nMarket: Futures\nOrder: MARKET\nStop: 44000\nTP1: 49000@100%\nOrder: LIMIT',
])
def test_market_reader_input_never_rewrites_priced_conflicting_or_freeform_text(draft):
    from capitalguard.application.services.signal_text_facts import explicit_market_reader_input
    assert explicit_market_reader_input(draft) == draft


@pytest.mark.asyncio
async def test_compact_market_header_reading_stands_and_numeric_entry_is_limit(monkeypatch):
    raw = 'BTCUSDT LONG Futures\nEntry: 46000\nStop: 44000\nTP1: 49000@100%'
    monkeypatch.setattr(tsh, 'read_signal_text', AsyncMock(return_value=SimpleNamespace(stage='READ', data={
        'asset':'BTCUSDT','side':'LONG','entry':'46000','stop_loss':'44000',
        'targets':[{'price':'49000','close_percent':100}],'market':'FUTURES',
    })))
    view = await tsh.build_preview_from_text(raw, 7, 8, None)
    # Market as read; order_type unstated by the reading, so the written
    # numeric entry is LIMIT by the owner's clue rule.
    assert (view['market'], view['order_type']) == ('Futures', 'LIMIT')
    assert 'LIMIT' in tsh.render_preview_card(view) and 'اقتُرح' not in tsh.render_preview_card(view)
