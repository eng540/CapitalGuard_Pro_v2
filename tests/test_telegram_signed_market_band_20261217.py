"""Telegram's real review callbacks share Core's signed MARKET command, not manual pricing."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from capitalguard.config import settings
from capitalguard.infrastructure.db.models import Channel, PublicationDelivery, Recommendation, RecommendationEvent, WebCommandAudit
from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
from capitalguard.interfaces.telegram import conversation_handlers as ch
from tests.test_p1_unified_activation_20261206 import _service, _analyst, _drain, registry  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize('market', ['Spot','Futures'])
@pytest.mark.parametrize('case', ['manual_market','limit','inside','outside','stale','no_venue','channel_changed','picker_review','inside_activation','channel_added_after_review','channel_revoked_after_review'])
async def test_chat_market_proof_and_manual_limit_remain_distinct(registry, monkeypatch, market, case):
    session = registry()
    actor, channel = _analyst(session)
    svc, announced = _service(monkeypatch)
    monkeypatch.setattr(settings, 'API_KEY', 'isolated-telegram-signed-band-key')
    monkeypatch.setattr(ch, 'independent_read_session', lambda: nullcontext(session))
    monkeypatch.setattr(ch, 'get_service', lambda _, name, _type: {'creation_service':svc,'price_service':svc.price_service}[name])
    monkeypatch.setattr(ch, 'handle_timeout', AsyncMock(return_value=False))
    svc.price_service.get_cached_price.return_value = None if case in ('manual_market','no_venue') else 104
    svc.price_service.get_timed_futures_quote = AsyncMock(return_value=None)
    svc.price_service.get_timed_spot_quote = AsyncMock(return_value=None)
    if case != "inside_activation":
        svc.schedule_activation_after_commit = Mock()
    order_type = 'LIMIT' if case == 'limit' else 'MARKET'
    draft = {'asset':'BTCUSDT','market':market,'side':'LONG','order_type':order_type}
    user = SimpleNamespace(id=actor.telegram_user_id, is_bot=False)
    ctx = SimpleNamespace(user_data={ch.DRAFT_KEY:draft})
    msg = SimpleNamespace(reply_text=AsyncMock(),reply_html=AsyncMock())
    update = SimpleNamespace(effective_user=user,effective_chat=SimpleNamespace(type='private'),
                             message=msg,effective_message=msg,callback_query=None)
    now = datetime.now(timezone.utc) - timedelta(seconds=1)
    orig = CardObservedQuote('BTCUSDT',market,'BINANCE_WS',Decimal('104'),now)
    svc.alert_service.observed_card_quote.return_value = None if case in ('manual_market','no_venue') else orig
    msg.text = {'manual_market':'يدوي 100 95 110@40 115@60','limit':'100 95 110@40 115@60'}.get(case,'95 110@40 115@60')
    stage = await ch.prices_handler(update,ctx)
    if case in ('manual_market','no_venue'):
        assert stage == ch.AWAITING_PRICES
        assert ('LIMIT' if case=='manual_market' else 'سعر سوق موثّق') in msg.reply_text.await_args.args[0]
        assert session.query(Recommendation).count()==session.query(RecommendationEvent).count()==session.query(WebCommandAudit).count()==0
        svc.schedule_activation_after_commit.assert_not_called()
        return
    assert stage == ch.AWAITING_REVIEW
    assert session.query(Recommendation).count()==0
    if order_type == 'MARKET':
        assert '103.896' in msg.reply_html.await_args.args[0] and '104.104' in msg.reply_html.await_args.args[0]
        assert channel.title in msg.reply_html.await_args.args[0]
    latest_at = datetime.now(timezone.utc) - timedelta(seconds=15 if case=='stale' else 0)
    svc.alert_service.observed_card_quote.return_value = CardObservedQuote(
        'BTCUSDT',market,'BINANCE_WS',Decimal('104.11' if case=='outside' else '104.01'),latest_at)
    q = SimpleNamespace(id='fixture',data=ch.CallbackBuilder.create(ch.CallbackNamespace.RECOMMENDATION,'publish',draft['token'][:12]),
                        from_user=user,answer=AsyncMock(),message=msg,edit_message_text=AsyncMock())
    update.callback_query,update.message=q,None
    if case == 'channel_added_after_review':
        assert ch.CHANNEL_PICKER_KEY not in ctx.user_data
        session.add(Channel(analyst_id=actor.id, telegram_channel_id=channel.telegram_channel_id - 1000,
                            title='Not on the reviewed card', is_active=True))
        session.flush()
    if case == 'channel_revoked_after_review':
        assert ch.CHANNEL_PICKER_KEY not in ctx.user_data
        channel.is_active = False
        session.flush()
    observed_confirmation_channels = []
    if case in ('channel_added_after_review', 'channel_revoked_after_review'):
        original_confirm = ch.WebCommandService.confirm_analyst_recommendation

        async def capture_confirmation(service, db_session, **kwargs):
            observed_confirmation_channels.append(kwargs['recommendation']['target_channel_ids'])
            return await original_confirm(service, db_session, **kwargs)

        monkeypatch.setattr(ch.WebCommandService, 'confirm_analyst_recommendation', capture_confirmation)
    if case in ('channel_changed', 'picker_review'):
        ctx.user_data[ch.CHANNEL_PICKER_KEY] = set()
    if case == 'picker_review':
        first_token = draft['token']
        q.data=ch.CallbackBuilder.create(ch.CallbackNamespace.PUBLICATION, ch.CallbackAction.CONFIRM, first_token[:12])
        refuse = AsyncMock()
        monkeypatch.setattr(ch._mh.PortfolioController, '_deliver_outcome', refuse)
        assert await inspect.unwrap(ch.channel_picker_handler)(update,ctx,db_session=session,db_user=actor)==ch.AWAITING_CHANNELS
        assert draft['token'] == first_token
        refuse.assert_awaited_once(); assert refuse.await_args.args[0] is update and refuse.await_args.args[1] is ctx and 'لم تُختر قنوات بعد' in refuse.await_args.args[2] and refuse.await_args.kwargs.get('parse_mode') == 'HTML'
    else:
        await inspect.unwrap(ch.review_handler)(update,ctx,db_session=session,db_user=actor)
    if case in ('channel_added_after_review', 'channel_revoked_after_review'):
        assert observed_confirmation_channels == [{channel.telegram_channel_id}]
    if case in ('outside','stale','channel_changed','picker_review','channel_revoked_after_review'):
        assert session.query(Recommendation).count()==session.query(RecommendationEvent).count()==session.query(WebCommandAudit).count()==0
        if case == 'channel_revoked_after_review':
            assert session.query(PublicationDelivery).count() == 0
        svc.schedule_activation_after_commit.assert_not_called()
        return
    rec = session.query(Recommendation).one()
    assert rec.entry == Decimal('100' if case=='limit' else '104.01')
    if case == 'channel_added_after_review':
        delivery = session.query(PublicationDelivery).filter_by(recommendation_id=rec.id).one()
        assert delivery.telegram_channel_id == channel.telegram_channel_id
    event = session.query(RecommendationEvent).one()
    if case == 'limit':
        assert event.event_type == 'CREATED_PENDING'
    else:
        assert event.event_data['confirmed_venue_price']=='104.01'
        assert event.event_data['confirmed_price_delta']=='0.01'
        assert session.query(WebCommandAudit).count()==1
    if case == 'inside_activation':
        assert rec.is_shadow is True
        assert session.query(PublicationDelivery).filter_by(recommendation_id=rec.id).count() == 1
        assert not getattr(svc, '_activation_tasks', ())
        svc.alert_service.add_trigger_data.assert_not_awaited()
        announced.assert_not_awaited()
        rec_id = rec.id
        session.commit()
        assert await _drain(svc) == 1
        session.expire_all()
        assert session.get(Recommendation, rec_id).is_shadow is False
        svc.alert_service.add_trigger_data.assert_awaited_once()
        assert svc.alert_service.add_trigger_data.await_args.args[0]['id'] == rec_id
        announced.assert_awaited_once_with('BTCUSDT', market)
        svc.notifier.post_to_channel.assert_not_called()
    else:
        svc.schedule_activation_after_commit.assert_called_once()
        announced.assert_not_awaited()
