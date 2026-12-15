"""Synthetic source-specific authorization, with a real isolated publication ledger."""
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from telegram.error import Forbidden

from capitalguard.application.services.plan_source_access import authorize_plan_source
from capitalguard.application.services.trade_service import TradeService
from capitalguard.domain.entry_plan import EntryPlan
from capitalguard.infrastructure.db.models import PublicationDelivery, PublishedMessage, Recommendation, RecommendationStatusEnum
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.infrastructure.notify.telegram import TelegramNotifier
from capitalguard.interfaces.api.routers import webapp
from capitalguard.interfaces.telegram import commands, management_handlers as mh
from capitalguard.interfaces.telegram.schemas import TypedCallback

ACTOR = 700014
CHANNEL = -1000000000175
OTHER_CHANNEL = -1000000000184
MESSAGE = 84


def _member(uid=ACTOR, status='member', **kw):
    return NS(user=NS(id=uid), status=status, **kw)


@pytest.fixture
def source(db_session):
    users = UserRepository(db_session)
    owner = users.find_or_create(telegram_id=700013, first_name='Synthetic owner')
    actor = users.find_or_create(telegram_id=ACTOR, first_name='Synthetic actor')
    actor.is_active = True
    rec = Recommendation(analyst_id=owner.id, asset='BTCUSDT', side='LONG', entry=51, stop_loss=41,
                         targets=[{'price': '70', 'close_percent': 100}], status=RecommendationStatusEnum.PENDING,
                         market='Spot', native_order_kind='PLAN', native_acceptance_revision='telegram-plan:synthetic',
                         entry_plan_terms=EntryPlan.from_terms([{'price': '51', 'weight': '100'}], 900000).as_terms())
    db_session.add(rec)
    db_session.flush()
    post = PublishedMessage(recommendation_id=rec.id, telegram_channel_id=CHANNEL, telegram_message_id=MESSAGE)
    delivery = PublicationDelivery(recommendation_id=rec.id, telegram_channel_id=CHANNEL, telegram_message_id=MESSAGE,
                                   operation='CREATE', status='SENT', idempotency_key='synthetic-plan-create')
    db_session.add_all([post, delivery])
    db_session.flush()
    return rec, delivery, post, actor


@pytest.mark.asyncio
@pytest.mark.parametrize('status,allowed', [('member', True), ('administrator', True), ('creator', True),
                                              ('left', False), ('kicked', False), ('restricted', False)])
async def test_actor_membership_uses_exact_published_channel(db_session, source, status, allowed):
    rec, delivery, _, _ = source
    bot = NS(get_chat_member=AsyncMock(return_value=_member(status=status)))
    result = await authorize_plan_source(db_session, bot, actor_telegram_id=ACTOR, delivery_id=delivery.id)
    assert bool(result) is allowed
    bot.get_chat_member.assert_awaited_once_with(chat_id=CHANNEL, user_id=ACTOR)
    if result:
        assert (result.source.recommendation_id, result.source.channel_id, result.source.message_id) == (rec.id, CHANNEL, MESSAGE)


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['pending', 'update', 'other_channel', 'other_message', 'shadow', 'unreviewed'])
async def test_invalid_source_does_not_contact_telegram(db_session, source, state):
    rec, delivery, post, _ = source
    if state == 'pending':
        delivery.status = 'PENDING'
    elif state == 'update':
        delivery.operation = 'UPDATE'
    elif state == 'other_channel':
        post.telegram_channel_id = OTHER_CHANNEL
    elif state == 'other_message':
        post.telegram_message_id += 1
    elif state == 'shadow':
        rec.is_shadow = True
    else:
        rec.native_acceptance_revision = None
    db_session.flush()
    bot = NS(get_chat_member=AsyncMock())
    assert await authorize_plan_source(db_session, bot, actor_telegram_id=ACTOR, delivery_id=delivery.id) is None
    bot.get_chat_member.assert_not_awaited()


@pytest.mark.asyncio
async def test_wrong_actor_provider_error_or_revoked_post_fail_closed(db_session, source):
    _, delivery, post, _ = source
    bot = NS(get_chat_member=AsyncMock(return_value=_member(uid=ACTOR+1)))
    assert await authorize_plan_source(db_session, bot, actor_telegram_id=ACTOR, delivery_id=delivery.id) is None
    bot.get_chat_member.side_effect = Forbidden('synthetic unavailable')
    assert await authorize_plan_source(db_session, bot, actor_telegram_id=ACTOR, delivery_id=delivery.id) is None

    async def _revoked(**_):
        db_session.delete(post)
        db_session.flush()
        return _member()

    bot.get_chat_member.side_effect = _revoked
    assert await authorize_plan_source(db_session, bot, actor_telegram_id=ACTOR, delivery_id=delivery.id) is None


@pytest.mark.asyncio
async def test_start_writes_only_with_exact_actor_grant(db_session, source, monkeypatch):
    rec, delivery, _, _ = source
    writer = AsyncMock(return_value={'success': True})
    monkeypatch.setattr(commands, 'get_service', lambda *_: NS(create_trade_from_recommendation=writer))
    bot = NS(get_chat_member=AsyncMock(return_value=_member()))
    message = NS(reply_text=AsyncMock())
    update = NS(effective_user=NS(id=ACTOR), effective_chat=NS(id=ACTOR, type='private'), effective_message=message)
    await commands._start_linked_plan_monitor(update, NS(bot=bot), db_session, f'track_plan_{delivery.id}')
    writer.assert_awaited_once()
    assert writer.call_args.args == (str(ACTOR), rec.id)
    assert writer.call_args.kwargs['plan_source_grant'].source.delivery_id == delivery.id
    writer.reset_mock()
    bot.get_chat_member.return_value = _member(status='left')
    await commands._start_linked_plan_monitor(update, NS(bot=bot), db_session, f'track_plan_{delivery.id}')
    update.effective_chat = NS(id=ACTOR+1, type='private')
    await commands._start_linked_plan_monitor(update, NS(bot=bot), db_session, f'track_plan_{delivery.id}')
    writer.assert_not_awaited()
    assert message.reply_text.call_args.args == (commands._PLAN_TRACK_UNAVAILABLE,)


@pytest.mark.asyncio
async def test_follow_monitor_details_require_fresh_membership_and_exact_binding(db_session, source):
    rec, delivery, _, actor = source
    repo = Mock()
    trade = NS(user_id=actor.id, entry_plan_terms=rec.entry_plan_terms, source_plan_delivery_id=delivery.id,
               source_recommendation_id=rec.id, watched_channel=NS(user_id=actor.id, telegram_channel_id=CHANNEL, is_active=True),
               status='WATCHLIST')
    repo.get_user_trade_by_id.return_value = trade
    svc = TradeService.__new__(TradeService)
    svc.repo = repo
    repo._to_entity_from_user_trade.return_value = NS()
    bot = NS(get_chat_member=AsyncMock(return_value=_member()))
    assert svc.get_position_details_for_user(db_session, str(ACTOR), 'trade', 17) is None
    assert await svc.get_position_details_for_telegram(db_session, str(ACTOR), 'trade', 17, bot=bot)
    repo._to_entity_from_user_trade.reset_mock()
    bot.get_chat_member.return_value = _member(status='left')
    assert await svc.get_position_details_for_telegram(db_session, str(ACTOR), 'trade', 17, bot=bot) is None
    bot.get_chat_member.return_value = _member()
    trade.watched_channel.telegram_channel_id = OTHER_CHANNEL
    assert await svc.get_position_details_for_telegram(db_session, str(ACTOR), 'trade', 17, bot=bot) is None
    trade.source_plan_delivery_id = None
    assert await svc.get_position_details_for_telegram(db_session, str(ACTOR), 'trade', 17, bot=bot) is None
    repo._to_entity_from_user_trade.assert_not_called()


@pytest.mark.asyncio
async def test_generic_signal_cannot_render_plan_or_request_price(db_session, source, monkeypatch):
    rec, _, _, _ = source
    lifecycle = NS(repo=Mock())
    lifecycle.repo.get.return_value = rec
    price = NS(get_cached_price=AsyncMock())
    monkeypatch.setattr(webapp, 'session_scope', lambda: nullcontext(db_session))
    request = NS(app=NS(state=NS(services={'lifecycle_service': lifecycle, 'price_service': price})))
    assert await webapp.get_signal_details(rec.id, request) == {'ok': False, 'error': 'Signal not found'}
    lifecycle.repo._to_entity.assert_not_called()
    price.get_cached_price.assert_not_called()


@pytest.mark.asyncio
async def test_channel_refresh_checks_click_destination_and_actor_before_render(db_session, source, monkeypatch):
    rec, delivery, _, actor = source
    lifecycle = NS(repo=Mock())
    lifecycle.repo.get.return_value = rec
    lifecycle.repo._to_entity.return_value = NS(status='ACTIVE')
    monkeypatch.setattr(mh, 'get_service', lambda *_: lifecycle)
    render, edit = AsyncMock(return_value='private plan'), AsyncMock(return_value=mh._MessageEditOutcome.EDITED)
    monkeypatch.setattr(mh, '_render_observed_card', render)
    monkeypatch.setattr(mh, '_edit_message_outcome', edit)
    bot = NS(username='SyntheticBot', get_chat_member=AsyncMock(return_value=_member()))
    query = NS(message=NS(chat_id=OTHER_CHANNEL, message_id=MESSAGE), answer=AsyncMock())
    update = NS(callback_query=query, effective_chat=NS(type='channel', id=OTHER_CHANNEL), effective_user=NS(id=ACTOR))
    args = (update, NS(bot=bot), db_session, actor, TypedCallback('rec', 'refresh', [str(rec.id)]))
    await mh.PortfolioController.handle_refresh(*args)
    render.assert_not_called()
    edit.assert_not_called()
    bot.get_chat_member.assert_not_awaited()
    update.effective_chat.id = query.message.chat_id = CHANNEL
    bot.get_chat_member.return_value = _member(status='left')
    await mh.PortfolioController.handle_refresh(*args)
    render.assert_not_called()
    edit.assert_not_called()
    bot.get_chat_member.return_value = _member()
    await mh.PortfolioController.handle_refresh(*args)
    render.assert_awaited_once()
    assert edit.call_args.args[1:3] == (CHANNEL, MESSAGE)
    assert edit.call_args.args[4].inline_keyboard[0][0].url.endswith(f'track_plan_{delivery.id}')


@pytest.mark.asyncio
async def test_notifier_will_not_render_unbound_plan():
    n = TelegramNotifier.__new__(TelegramNotifier)
    n.render_trade_card = AsyncMock()
    rec = NS(id=81, native_order_kind='PLAN')
    assert await n.post_to_channel(CHANNEL, rec) is None
    assert not await n.edit_recommendation_card_by_ids(CHANNEL, MESSAGE, rec)
    n.render_trade_card.assert_not_awaited()
