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
    # Keep price assertions independent of DB reads. A positive fixture
    # also verifies that the exact source supplied by Core survives refresh.
    lookups = []
    def source(_session, **scope):
        lookups.append(scope)
        return SimpleNamespace(delivery_id=88) if case == "same_market" else None
    monkeypatch.setattr(h, "resolve_scalar_source", source)
    await inspect.unwrap(h.on_public_refresh_callback)(update,ctx,None,db_user=SimpleNamespace(is_active=True))
    kwargs = bot.edit_message_text.await_args.kwargs
    assert (kwargs['chat_id'],kwargs['message_id'])==(-101,87)
    assert lookups == [{"rec_id": 7, "channel_id": -101, "message_id": 87}]
    if case == "same_market":
        assert kwargs["reply_markup"].inline_keyboard[0][0].url.endswith("track_post_88")
        assert kwargs["reply_markup"].inline_keyboard[1][0].url.endswith("analysis_post_88")
        assert 'Price:' not in kwargs['text'] and 'المخاطرة' not in kwargs['text']
        assert 'سعر الدخول:' in kwargs['text'] and 'وقف الخسارة:' in kwargs['text']
        assert q.answer.await_args.args[0] == 'تم تحديث بطاقة التوصية. افتح التحليل للاطّلاع على التفاصيل.'
        price.assert_not_awaited()
        return
    assert ('السعر المرصود: <code>92.000</code>' in kwargs['text']) if expected else ('السعر المرصود: ⚪ غير متاح' in kwargs['text'])
    assert 'السعر المرصود: <code>100.000</code>' not in kwargs['text']
    price.assert_not_awaited()
    answer = q.answer.await_args.args[0]
    if case in {'blocked_edit','deleted_card','missing_no_quote','denied_no_quote'}:
        assert answer == '⚠️ تعذّر تحديث البطاقة'
    elif case == 'same_content':
        assert answer == 'البطاقة محدثة بالفعل. لم يطرأ تغيير.'
    elif case == 'same_no_quote':
        assert answer == 'لم تتغير البطاقة. سعر المنصة الموثّق غير متاح الآن.'
    elif expected:
        assert 'تم تحديث الأسعار' in answer
    else:
        assert 'غير متاح' in answer and 'تم تحديث الأسعار' not in answer


@pytest.mark.asyncio
@pytest.mark.parametrize('reference,market,side,entry,stop,quote,expected', [
    ('R-000063', 'Futures', 'LONG', '42760.50', '42000', '42827.80', '+0.16%'),
    ('R-000064', 'Futures', 'SHORT', '42816.70', '43200', '42797.70', '+0.04%'),
    ('R-000065', 'Spot', 'LONG', '42800.00', '42000', '42801.25', '+0.00%'),
])
async def test_channel_case_uses_typed_entry_and_market_scoped_display(monkeypatch, reference, market, side, entry, stop, quote, expected):
    from decimal import Decimal
    from unittest.mock import Mock
    from capitalguard.application.services.native_stage_b_spot_live import LiveSpotEvidenceOwner
    from capitalguard.domain.value_objects import Price, Side
    import time

    observed = datetime.now(timezone.utc)
    legacy = StreamCardQuotes()
    legacy.observe('Futures', dict(symbol='BTCUSDT', price=quote if market == 'Futures' else '43123.45',
                                  venue_ts=int(observed.timestamp() * 1000), replay=False))
    owner = LiveSpotEvidenceOwner(None)
    owner._checks = (1, 1, True, time.monotonic())
    owner._card_verified_generation = owner._generation
    owner._card_live_tick = (owner._generation, 700, int(observed.timestamp() * 1_000_000), quote)
    notifier = TelegramNotifier.__new__(TelegramNotifier)
    notifier.card_quote_reader = legacy.get
    notifier.native_spot_card_quote_reader = Mock(side_effect=owner.live_card_quote)
    targets = ['42580', '42354'] if side == 'SHORT' else ['44580', '44854']
    rec = _rec(market=market, side=Side(side), entry=Price(Decimal(entry)), stop_loss=Price(Decimal(stop)),
               targets=SimpleNamespace(values=[{'price': value, 'close_percent': 50} for value in targets]),
               display_ref=reference)
    lifecycle = SimpleNamespace(repo=SimpleNamespace(get=lambda *_: rec, _to_entity=lambda row: row))
    monkeypatch.setattr(h, 'get_service', lambda *_: lifecycle)
    bot = SimpleNamespace(username='FixtureBot', edit_message_text=AsyncMock())
    ctx = SimpleNamespace(bot_data={'services': {'notifier': notifier}}, bot=bot)
    q = SimpleNamespace(data='rec:refresh:7', message=SimpleNamespace(chat_id=-101, message_id=87), answer=AsyncMock())
    update = SimpleNamespace(callback_query=q, effective_chat=SimpleNamespace(type='channel'))
    before = await notifier.render_trade_card(rec, bot.username)
    if market == 'Spot':
        assert 'السعر المرصود: ⚪ غير متاح' in before  # authenticated preview/publish consumers do not gain a quote source
    notifier.native_spot_card_quote_reader.assert_not_called()
    # Quote fixtures do not carry a saved scalar delivery; that lookup is tested separately.
    monkeypatch.setattr(h, "resolve_scalar_source", lambda *_args, **_kwargs: None)
    await inspect.unwrap(h.on_public_refresh_callback)(update, ctx, None, db_user=SimpleNamespace(is_active=True))
    text = bot.edit_message_text.await_args.kwargs['text']
    assert f'السعر المرصود: <code>{Decimal(quote):,.2f}</code>' in text
    assert expected in text and 'رُصد ' in text
    assert '43,123.45' not in text and 'تم تحديث الأسعار' in q.answer.await_args.args[0]
    if market == 'Futures':
        notifier.native_spot_card_quote_reader.assert_not_called()
    else:
        notifier.native_spot_card_quote_reader.assert_called_once_with('BTCUSDT')
        owner._card_live_tick = (owner._generation, 700, int((observed - timedelta(seconds=11)).timestamp() * 1_000_000), quote)
        text = await notifier.render_trade_card(rec, bot.username, channel_refresh=True)
        assert 'السعر المرصود: ⚪ غير متاح' in text and '43,123.45' not in text
