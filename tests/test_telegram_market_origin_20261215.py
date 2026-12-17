"""Actual Telegram creation handler and Core boundary, no Telegram/provider calls or DB writes."""
from contextlib import nullcontext
from decimal import Decimal
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import creation_service as core
from capitalguard.application.services.telegram_market_entry import MANUAL, VENUE, TelegramMarketReview
from capitalguard.interfaces.telegram import conversation_handlers as ch


def harness(monkeypatch, quotes, *, active=True, chat='private', forward=False):
    user = SimpleNamespace(id=1, telegram_user_id=42, user_type=core.UserTypeEntity.ANALYST, is_active=active)
    monkeypatch.setattr(ch, 'independent_read_session', lambda: nullcontext(object()))
    monkeypatch.setattr(ch, 'UserRepository', lambda _: SimpleNamespace(find_by_telegram_id=lambda id: user if id==42 else None))
    monkeypatch.setattr(core, 'UserRepository', lambda _: SimpleNamespace(find_by_telegram_id=lambda id: user if id==42 else None))
    monkeypatch.setattr(core.IdentityService, 'recommendation_identity', lambda *_: ('REC-SYNTHETIC', 1))
    monkeypatch.setattr(ch, 'ChannelRepository', lambda _: SimpleNamespace(list_by_analyst=lambda *_a, **_k: []))
    price = SimpleNamespace(get_cached_price=AsyncMock(side_effect=quotes))
    creation = core.CreationService.__new__(core.CreationService)
    creation.price_service, creation.outbox_service = price, None
    creation.repo = SimpleNamespace(_to_entity=lambda row: row)
    creation.schedule_activation_after_commit = MagicMock()
    monkeypatch.setattr(ch, 'get_service', lambda _ctx, name, _type: {'creation_service': creation, 'price_service': price}[name])
    monkeypatch.setattr(ch, 'handle_timeout', AsyncMock(return_value=False))
    draft = {'asset':'BTCUSDT', 'market':'Futures', 'side':'LONG', 'order_type':'MARKET'}
    ctx = SimpleNamespace(user_data={ch.DRAFT_KEY: draft})
    actor = SimpleNamespace(id=42, is_bot=False)
    message = SimpleNamespace(reply_text=AsyncMock(), reply_html=AsyncMock(), forward_origin=object() if forward else None)
    update = SimpleNamespace(effective_user=actor, effective_chat=SimpleNamespace(type=chat), message=message,
                             effective_message=message, callback_query=None)
    return SimpleNamespace(creator=creation, price=price, actor=actor, draft=draft, ctx=ctx, update=update,
                           user=user, db=MagicMock(), message=message)


async def type_prices(h, text):
    h.update.message.text = text
    return await ch.prices_handler(h.update, h.ctx)


async def publish(h, token=None):
    token = token or h.draft['token']
    query = SimpleNamespace(id='fixture', data=ch.CallbackBuilder.create(ch.CallbackNamespace.RECOMMENDATION, 'publish', token[:12]),
                           from_user=h.actor, answer=AsyncMock(), message=h.message, edit_message_text=AsyncMock())
    h.update.callback_query = query
    h.update.message = None
    return await inspect.unwrap(ch.review_handler)(h.update, h.ctx, db_session=h.db, db_user=h.user)


def event_data(h):
    return h.db.add.call_args_list[1].args[0].event_data


@pytest.mark.asyncio
async def test_only_explicit_manual_can_be_saved_and_is_not_execution_or_observation(monkeypatch):
    h = harness(monkeypatch, [None, None])
    assert await type_prices(h, 'يدوي 97 80 110@100') == ch.AWAITING_REVIEW
    assert TelegramMarketReview.from_state(h.draft[ch._MARKET_REVIEW_KEY]).origin == MANUAL
    text = h.message.reply_html.await_args.args[0]
    assert 'يدوي' in text and '97' in text and 'Market Price:' not in text
    assert await publish(h) == ch.ConversationHandler.END
    assert h.db.add.call_args_list[0].args[0].entry == Decimal('97')
    data = event_data(h)
    assert data['entry_source'] == MANUAL and data['execution_evidence'] is False
    assert 'observed_price' not in data and 'observation' not in data
    h.creator.schedule_activation_after_commit.assert_called_once()
    for call in h.price.get_cached_price.await_args_list:
        assert call.args == ('BTCUSDT', 'Futures', True) and call.kwargs == {'allow_coingecko':False}


@pytest.mark.asyncio
async def test_old_aggregate_like_draft_and_unavailable_quote_cannot_reach_db(monkeypatch):
    h = harness(monkeypatch, [None])
    h.draft.update(entry=Decimal('88'), token='archived-draft-token')
    assert await type_prices(h, '80 110@100') == ch.AWAITING_PRICES
    assert 'entry' not in h.draft and 'token' not in h.draft
    h.draft.update(entry=Decimal('88'), stop_loss=Decimal('80'), targets=[{'price': Decimal('110'), 'close_percent':100}],
                   token='archived-draft-token', entry_source='ANALYST_MANUAL')
    assert await publish(h) == ch.AWAITING_PRICES
    h.db.add.assert_not_called()
    h.price.get_cached_price.assert_awaited_once()
    h.creator.schedule_activation_after_commit.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('options', [{'active':False}, {'chat':'group'}, {'forward':True}])
async def test_nonverified_manual_input_cannot_create_review(monkeypatch, options):
    h = harness(monkeypatch, [], **options)
    assert await type_prices(h, 'يدوي 97 80 110@100') == ch.AWAITING_PRICES
    assert ch._MARKET_REVIEW_KEY not in h.draft
    h.price.get_cached_price.assert_not_awaited()
    h.db.add.assert_not_called()


@pytest.mark.asyncio
async def test_venue_return_after_manual_requires_new_review_no_write_and_rotates_token(monkeypatch):
    h = harness(monkeypatch, [None, 104.0, 104.0])
    assert await type_prices(h, 'يدوي 97 80 110@100') == ch.AWAITING_REVIEW
    old = h.draft['token']
    assert await publish(h) == ch.AWAITING_REVIEW
    h.db.add.assert_not_called()
    assert h.draft['token'] != old and TelegramMarketReview.from_state(h.draft[ch._MARKET_REVIEW_KEY]).origin == VENUE
    assert h.draft['targets'][0]['price'] == Decimal('110')
    text = h.message.reply_html.await_args.args[0]
    assert '104' in text and 'يلزم معاينة جديدة إذا تغيّر السعر' in text
    assert await publish(h) == ch.ConversationHandler.END
    assert h.db.add.call_args_list[0].args[0].entry == Decimal('104')
    assert event_data(h)['entry_source'] == VENUE and event_data(h)['observed_price'] == '104.0'


@pytest.mark.asyncio
@pytest.mark.parametrize('confirmation_quote', [None, 111.0])
async def test_venue_loss_or_invalidated_levels_require_new_input(monkeypatch, confirmation_quote):
    h = harness(monkeypatch, [104.0, confirmation_quote])
    assert await type_prices(h, '80 110@100') == ch.AWAITING_REVIEW
    assert await publish(h) == ch.AWAITING_PRICES
    h.db.add.assert_not_called()
    assert ch._MARKET_REVIEW_KEY not in h.draft
    h.creator.schedule_activation_after_commit.assert_not_called()
    expected = ch._MARKET_QUOTE_UNAVAILABLE if confirmation_quote is None else ch._MARKET_LEVELS_REJECTED
    assert h.update.callback_query.edit_message_text.await_args.kwargs['text'] == expected


@pytest.mark.asyncio
async def test_material_term_edit_invalidates_review_even_with_exact_manual_value(monkeypatch):
    h = harness(monkeypatch, [None])
    assert await type_prices(h, 'يدوي 97 80 110@100') == ch.AWAITING_REVIEW
    h.draft['targets'][0]['price'] = Decimal('111')
    assert await publish(h) == ch.AWAITING_PRICES
    h.db.add.assert_not_called()
    assert h.price.get_cached_price.await_count == 1


@pytest.mark.asyncio
async def test_existing_other_core_callers_keep_fallback_shape(monkeypatch):
    h = harness(monkeypatch, [None])
    row, _ = await h.creator.create_and_publish_recommendation_async('42', h.db, **h.draft,
        entry=Decimal('97'), stop_loss=Decimal('80'), targets=[{'price':Decimal('110'),'close_percent':100}])
    assert row.entry == Decimal('97')
    assert event_data(h)['observation'] == 'PRICE_OBSERVED' and 'entry_source' not in event_data(h)


@pytest.mark.asyncio
async def test_redis_supported_server_state_survives_roundtrip_and_note_refresh(monkeypatch):
    from capitalguard.interfaces.api.main import _dump_persistence, _load_persistence

    h = harness(monkeypatch, [None, None])
    assert await type_prices(h, 'يدوي 97 80 110@100') == ch.AWAITING_REVIEW
    h.ctx.user_data = _load_persistence(_dump_persistence(h.ctx.user_data))
    h.draft = h.ctx.user_data[ch.DRAFT_KEY]
    token = h.draft['token']
    h.draft['notes'] = 'different note, same reviewed financial terms'
    assert await ch.show_review_card(h.update, h.ctx) == ch.AWAITING_REVIEW
    assert h.draft['token'] == token
    await publish(h)
    assert event_data(h)['entry_source'] == MANUAL


@pytest.mark.asyncio
@pytest.mark.parametrize(('quote', 'reason'), [(None, ch._MARKET_QUOTE_UNAVAILABLE),
                                               (111.0, ch._MARKET_LEVELS_REJECTED)])
async def test_unreviewed_pasted_market_uses_selected_venue_and_explains_rejection(monkeypatch, quote, reason):
    h = harness(monkeypatch, [quote])
    h.draft['market'] = 'Spot'
    h.draft.update(entry=Decimal('88'), stop_loss=Decimal('80'), targets=[{'price':Decimal('110'),'close_percent':100}])
    assert await ch.show_review_card(h.update, h.ctx) == ch.AWAITING_PRICES
    assert 'entry' not in h.draft and 'token' not in h.draft
    h.message.reply_html.assert_not_awaited()
    h.message.reply_text.assert_awaited_once_with(reason)
    h.price.get_cached_price.assert_awaited_once_with('BTCUSDT', 'Spot', True, allow_coingecko=False)
    h.db.add.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('value', ['97.000000001', '97.0000000000000000000000000000001', '1000000000000', '0', 'Infinity'])
async def test_manual_entry_rejects_values_that_cannot_be_stored_exactly(monkeypatch, value):
    h = harness(monkeypatch, [])
    assert await type_prices(h, f'يدوي {value} 80 110@100') == ch.AWAITING_PRICES
    assert ch._MARKET_REVIEW_KEY not in h.draft
    h.price.get_cached_price.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_audit_reloads_from_real_disposable_db_and_labels_card(monkeypatch, db_session):
    from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
    from capitalguard.interfaces.telegram import ui_texts

    h = harness(monkeypatch, [None, None])
    analyst = UserRepository(db_session).find_or_create(
        telegram_id=42, first_name='Fixture', user_type=core.UserTypeEntity.ANALYST, is_active=True,
    )
    h.user.id = analyst.id
    h.db = db_session
    h.creator.repo = RecommendationRepository()
    assert await type_prices(h, 'يدوي ٩٧٫٠٠٠٠٠٠٠١ 80 110@100') == ch.AWAITING_REVIEW
    await publish(h)
    db_session.expire_all()
    rec = db_session.query(core.Recommendation).one()
    event = db_session.query(core.RecommendationEvent).one()
    assert rec.entry == Decimal('97.00000001') and rec.is_shadow
    assert event.event_data['entry_source'] == MANUAL and 'observed_price' not in event.event_data
    text = await ui_texts.build_trade_card_text(h.creator.repo._to_entity(rec), 'FixtureBot', raise_on_error=True)
    assert '97.00000001' in text and 'يدوي' in text


@pytest.mark.asyncio
async def test_channel_picker_confirmation_uses_same_manual_origin_boundary(monkeypatch):
    h = harness(monkeypatch, [None, None])
    selected = -10001
    repo = lambda _: SimpleNamespace(list_by_analyst=lambda *_args, **_kw: [SimpleNamespace(telegram_channel_id=selected)])
    monkeypatch.setattr(ch, 'ChannelRepository', repo)
    monkeypatch.setattr(core, 'ChannelRepository', repo)
    assert await type_prices(h, 'يدوي 97 80 110@100') == ch.AWAITING_REVIEW
    h.ctx.user_data[ch.CHANNEL_PICKER_KEY] = {selected}
    h.update.callback_query = SimpleNamespace(
        id='fixture', from_user=h.actor, answer=AsyncMock(), message=h.message, edit_message_text=AsyncMock(),
        data=ch.CallbackBuilder.create(ch.CallbackNamespace.PUBLICATION, ch.CallbackAction.CONFIRM, h.draft['token'][:12]),
    )
    h.update.message = None
    assert await inspect.unwrap(ch.channel_picker_handler)(h.update, h.ctx, db_session=h.db, db_user=h.user) == ch.ConversationHandler.END
    assert event_data(h)['entry_source'] == MANUAL
    h.creator.schedule_activation_after_commit.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('market', ['Spot', 'Futures'])
async def test_valid_moved_venue_price_never_creates_or_publishes_reviewed_market(monkeypatch, market):
    h = harness(monkeypatch, ['104.12500000', '104.12500001', '104.12500001'])
    h.draft['market'] = market
    assert await type_prices(h, '80 110@100') == ch.AWAITING_REVIEW
    original = h.draft['token']
    assert await publish(h) == ch.AWAITING_REVIEW
    h.db.add.assert_not_called()
    h.creator.schedule_activation_after_commit.assert_not_called()
    assert h.draft['token'] != original
    assert TelegramMarketReview.from_state(h.draft[ch._MARKET_REVIEW_KEY]).entry == Decimal('104.12500001')
    assert await publish(h) == ch.ConversationHandler.END
    assert h.db.add.call_args_list[0].args[0].entry == Decimal('104.12500001')
    assert event_data(h)['observed_price'] == '104.12500001'
    h.creator.schedule_activation_after_commit.assert_called_once()


@pytest.mark.asyncio
async def test_changed_review_in_channel_picker_leaves_real_database_and_outbox_empty(monkeypatch, db_session):
    from capitalguard.infrastructure.db.models import PublicationDelivery
    from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

    h = harness(monkeypatch, ['104.00', '104.01'])
    analyst = UserRepository(db_session).find_or_create(
        telegram_id=42, first_name='Fixture', user_type=core.UserTypeEntity.ANALYST, is_active=True,
    )
    h.user.id = analyst.id
    h.creator.repo = RecommendationRepository()
    h.db = db_session
    channel = -10001
    repo = lambda _: SimpleNamespace(list_by_analyst=lambda *_args, **_kw: [SimpleNamespace(telegram_channel_id=channel)])
    monkeypatch.setattr(ch, 'ChannelRepository', repo)
    monkeypatch.setattr(core, 'ChannelRepository', repo)
    assert await type_prices(h, '80 110@100') == ch.AWAITING_REVIEW
    h.ctx.user_data[ch.CHANNEL_PICKER_KEY] = {channel}
    h.update.callback_query = SimpleNamespace(
        id='fixture', from_user=h.actor, answer=AsyncMock(), message=h.message, edit_message_text=AsyncMock(),
        data=ch.CallbackBuilder.create(ch.CallbackNamespace.PUBLICATION, ch.CallbackAction.CONFIRM, h.draft['token'][:12]),
    )
    h.update.message = None
    assert await inspect.unwrap(ch.channel_picker_handler)(h.update, h.ctx, db_session=h.db, db_user=h.user) == ch.AWAITING_REVIEW
    assert not db_session.query(core.Recommendation).count()
    assert not db_session.query(core.RecommendationEvent).count()
    assert not db_session.query(PublicationDelivery).count()
    h.creator.schedule_activation_after_commit.assert_not_called()
