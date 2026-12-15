"""Synthetic channel callback; Telegram and venue network must never be contacted."""
import inspect
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.price_service import PriceService
from capitalguard.infrastructure.market.card_quotes import StreamCardQuotes
from capitalguard.infrastructure.notify.telegram import TelegramNotifier
from capitalguard.interfaces.telegram import management_handlers as h
from tests.test_ui_texts_html_escape import _rec


@pytest.mark.asyncio
@pytest.mark.parametrize('case,expected', [('same_market','92.000'),('other_market',None),('other_symbol',None),
    ('stale',None),('replay',None),('unbound',None),('blocked_edit','92.000'),('deleted_card','92.000'),('same_content','92.000'),('same_no_quote',None),('missing_no_quote',None),('denied_no_quote',None)])
async def test_public_callback_uses_existing_scoped_quote_or_says_unavailable(monkeypatch, case, expected):
    from capitalguard.boot import build_services
    price = AsyncMock(side_effect=AssertionError('channel rendering cannot request any price'))
    monkeypatch.setattr(PriceService,'get_cached_price',price)
    monkeypatch.setattr(TelegramNotifier,'_init_bot_info',AsyncMock())
    services = build_services()
    notifier, lifecycle, alert = (services[key] for key in ('notifier','lifecycle_service','alert_service'))
    assert isinstance(lifecycle,LifecycleService) and lifecycle.notifier is notifier
    card = _rec(market='Spot')
    lifecycle.repo = SimpleNamespace(get=lambda session, key: card, _to_entity=lambda row: row)
    quotes = StreamCardQuotes()
    alert.streamer = SimpleNamespace(card_quotes=quotes)
    venue_at = datetime.now(timezone.utc) - timedelta(seconds=(11 if case == 'stale' else 0))
    quotes.observe('Futures' if case == 'other_market' else 'Spot', {
        'symbol':'LINKUSDT' if case == 'other_symbol' else 'BTCUSDT',
        'price':'92', 'replay':case == 'replay', 'venue_ts':int(venue_at.timestamp()*1000),
    })
    if case in {'unbound','same_no_quote','missing_no_quote','denied_no_quote'}:
        notifier.card_quote_reader = None
    failure = {'blocked_edit': RuntimeError('synthetic write failure'),
               'deleted_card': BadRequest('Message to edit not found'),
               'same_content': BadRequest('Message is not modified'),
               'same_no_quote': BadRequest('Message is not modified'),
               'missing_no_quote': BadRequest('Message to edit not found'),
               'denied_no_quote': BadRequest('Message cannot be edited')}.get(case)
    bot = SimpleNamespace(username='FixtureBot',edit_message_text=AsyncMock(side_effect=failure))
    ctx = SimpleNamespace(bot_data={'services':services},bot=bot)
    q = SimpleNamespace(data='rec:refresh:7',message=SimpleNamespace(chat_id=-101,message_id=87),answer=AsyncMock())
    update = SimpleNamespace(callback_query=q,effective_chat=SimpleNamespace(type='channel'))
    await inspect.unwrap(h.on_public_refresh_callback)(update,ctx,None,db_user=SimpleNamespace(is_active=True))
    kwargs = bot.edit_message_text.await_args.kwargs
    assert (kwargs['chat_id'],kwargs['message_id'])==(-101,87)
    assert ('Price: <code>92.000</code>' in kwargs['text']) if expected else ('Price: ⚪ غير متاح' in kwargs['text'])
    assert 'Price: <code>100.000</code>' not in kwargs['text']
    price.assert_not_awaited()
    answer = q.answer.await_args.args[0]
    if case in {'blocked_edit','deleted_card','missing_no_quote','denied_no_quote'}:
        assert answer == '⚠️ Update Failed'
    elif case == 'same_content':
        assert answer == 'البطاقة محدثة بالفعل. لم يطرأ تغيير.'
    elif case == 'same_no_quote':
        assert answer == 'لم تتغير البطاقة. سعر المنصة الموثّق غير متاح الآن.'
    elif expected:
        assert 'Prices Updated' in answer
    else:
        assert 'غير متاح' in answer and 'Prices Updated' not in answer
