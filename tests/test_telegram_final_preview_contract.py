"""Synthetic approval contracts; the writer is a mock, never invoked on denial."""
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services.creation_service import RecommendationValidationError
from capitalguard.config import settings
from capitalguard.domain import preview_binding as binding
from capitalguard.interfaces.telegram import conversation_handlers as telegram


ACTOR = 12345
NOW = datetime(2026, 12, 17, tzinfo=timezone.utc).timestamp()
FIXED_REVIEW_KEY = '_telegram_fixed_review'


@pytest.fixture
def review(monkeypatch, db_session):
    from tests.test_webapp_analyst_preview_confirm import _analyst_and_channel

    _, channel = _analyst_and_channel(db_session, ACTOR)
    monkeypatch.setattr(settings, 'API_KEY', 'fixture-preview-key')
    clock = SimpleNamespace(time=lambda: NOW)
    monkeypatch.setattr(binding, 'time', clock)
    payload = {'asset': 'BTCUSDT', 'market': 'Futures', 'side': 'LONG', 'order_type': 'LIMIT',
               'entry': Decimal('100'), 'stop_loss': Decimal('90'), 'notes': 'reviewed', 'leverage_x': 2,
               'targets': [{'price': Decimal('110'), 'close_percent': 60},
                           {'price': Decimal('115'), 'close_percent': 40}], 'target_channel_ids': {channel.telegram_channel_id}}
    envelope = binding.bind_analyst_preview(settings.API_KEY, ACTOR, payload, {'order_type': 'LIMIT', 'entry': '100'})
    draft = {**payload, 'token': 'current-ui-revision', FIXED_REVIEW_KEY: {**envelope, 'revision': 'current-ui-revision'}}
    writer = SimpleNamespace(create_and_publish_recommendation_async=AsyncMock(return_value=(object(), {})))
    return draft, writer, clock, db_session


@pytest.mark.asyncio
@pytest.mark.parametrize(('field', 'value'), [
    ('asset', 'ETHUSDT'), ('side', 'SHORT'), ('market', 'Spot'), ('order_type', 'STOP_MARKET'),
    ('entry', Decimal('101')), ('stop_loss', Decimal('89')), ('notes', 'updated'), ('leverage_x', 3),
    ('targets', [{'price': Decimal('111'), 'close_percent': 60}, {'price': Decimal('115'), 'close_percent': 40}]),
    ('targets', [{'price': Decimal('110'), 'close_percent': 55}, {'price': Decimal('115'), 'close_percent': 45}]),
    ('target_channel_ids', {102}), ('entry_plan_terms', {'legs': [{'price': '100'}]}),
])
async def test_changed_fixed_terms_require_fresh_approval(review, field, value):
    draft, writer, _, db = review
    with pytest.raises(RecommendationValidationError, match='signed preview'):
        await telegram._save_reviewed_draft(writer, str(ACTOR), db, {**draft, field: value})
    writer.create_and_publish_recommendation_async.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['missing', 'expired', 'actor', 'revision'])
async def test_fixed_confirmation_requires_fresh_actor_bound_proof(review, reason):
    draft, writer, clock, db = review
    actor = ACTOR
    if reason == 'missing':
        draft.pop(FIXED_REVIEW_KEY)
    elif reason == 'expired':
        clock.time = lambda: NOW + binding.PREVIEW_TOKEN_TTL_SECONDS
    elif reason == 'actor':
        actor += 1
    else:
        draft['token'] = 'new-ui-revision'
    with pytest.raises(RecommendationValidationError, match='signed preview'):
        await telegram._save_reviewed_draft(writer, str(actor), db, draft)
    writer.create_and_publish_recommendation_async.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['guided', 'rec', 'editor', 'text_signal'])
async def test_matching_fixed_confirmation_reaches_existing_writer(review, mode):
    from tests.test_webapp_analyst_preview_confirm import _creation_service
    from capitalguard.infrastructure.db.models import PublicationDelivery, Recommendation, WebCommandAudit

    draft, _, _, db = review
    writer = _creation_service(with_outbox=True)
    terms = {**draft, 'input_mode': mode}
    created, original = await telegram._save_reviewed_draft(writer, str(ACTOR), db, terms)
    replay, repeated = await telegram._save_reviewed_draft(writer, str(ACTOR), db, terms)
    assert replay.id == created.id and repeated == original
    assert db.query(Recommendation).count() == db.query(WebCommandAudit).count() == db.query(PublicationDelivery).count() == 1


@pytest.mark.asyncio
async def test_direct_core_first_confirm_rejects_expired_review_before_writer(review, monkeypatch):
    from capitalguard.application.services.web_command_service import WebCommandError, WebCommandService

    draft, writer, clock, db = review
    clock.time = lambda: NOW + binding.PREVIEW_TOKEN_TTL_SECONDS
    command = WebCommandService()
    monkeypatch.setattr(command, 'require_analyst', lambda *_: SimpleNamespace(id=1, telegram_user_id=ACTOR))
    monkeypatch.setattr(command, '_replay_or_reject', lambda *_, **__: None)
    with pytest.raises(WebCommandError, match='Preview binding invalid'):
        await command.confirm_analyst_recommendation(
            object(), actor_telegram_id=ACTOR, idempotency_key='unused-first-attempt',
            creation_service=writer, recommendation=draft, preview_token=draft[FIXED_REVIEW_KEY]['preview_token'],
        )
    writer.create_and_publish_recommendation_async.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('display_fails', [False, True])
async def test_full_notes_are_rendered_before_confirmation(review, monkeypatch, display_fails):
    from contextlib import nullcontext
    from tests.test_webapp_analyst_preview_confirm import _creation_service
    from capitalguard.infrastructure.db.models import Recommendation

    draft, _, _, db = review
    service = _creation_service(with_outbox=True)
    draft['notes'] = '  بداية\n' + '📝<&' * 700 + '\nنهاية  '
    calls = []

    async def text(msg, **kwargs):
        calls.append(('notes', msg))

    async def html(msg, **kwargs):
        if display_fails:
            raise RuntimeError('fixture delivery failure')
        calls.append(('card', msg))

    message = SimpleNamespace(reply_text=text, reply_html=html)
    context = SimpleNamespace(user_data={telegram.DRAFT_KEY: draft})
    update = SimpleNamespace(effective_user=SimpleNamespace(id=ACTOR, is_bot=False),
                             effective_message=message, message=message, callback_query=None)
    monkeypatch.setattr(telegram, 'independent_read_session', lambda: nullcontext(db))
    monkeypatch.setattr(telegram, 'get_service', lambda _, name, _type: service if name == 'creation_service'
                        else SimpleNamespace(get_cached_price=AsyncMock(return_value=None)))
    state = await telegram.show_review_card(update, context)
    assert db.query(Recommendation).count() == 0
    if display_fails:
        assert state == telegram.AWAITING_PRICES and FIXED_REVIEW_KEY not in draft
        assert len(calls) == 1 and 'لم يُتح التأكيد' in calls[0][1]
    else:
        # D face: long notes are declared on the one preview and kept whole
        # in the signed record, never scattered as extra messages.
        assert state == telegram.AWAITING_REVIEW and calls[-1][0] == 'card'
        assert len(calls) == 1 and 'ملاحظاتك الطويلة محفوظة كاملة' in calls[0][1]
        envelope = draft[FIXED_REVIEW_KEY]
        assert envelope['preview']['notes'] == draft['notes']
        binding.verify_recommendation_preview(settings.API_KEY, envelope['preview_token'], ACTOR, draft)


@pytest.mark.asyncio
@pytest.mark.parametrize("paper_only", [False, True])
async def test_final_review_copy_matches_the_server_selected_mode(review, monkeypatch, paper_only):
    from contextlib import nullcontext
    from tests.test_webapp_analyst_preview_confirm import _creation_service
    from capitalguard.infrastructure.db.models import PublicationDelivery, Recommendation

    draft, _, _, db = review
    service = _creation_service(with_outbox=True)
    if paper_only:
        service.native_stage_b_acceptance_enabled = True
        service.native_spot_sequence_only = True
        service.native_spot_paper_analyst = ACTOR
        draft.update(order_type='BREAKOUT', market='Spot', leverage_x=None)
    message = SimpleNamespace(reply_text=AsyncMock(), reply_html=AsyncMock())
    context = SimpleNamespace(user_data={telegram.DRAFT_KEY: draft})
    update = SimpleNamespace(effective_user=SimpleNamespace(id=ACTOR, is_bot=False),
                             effective_message=message, message=message, callback_query=None)
    monkeypatch.setattr(telegram, 'independent_read_session', lambda: nullcontext(db))
    monkeypatch.setattr(telegram, 'get_service', lambda _, name, _type: service if name == 'creation_service'
                        else SimpleNamespace(get_cached_price=AsyncMock(return_value=None)))

    assert await telegram.show_review_card(update, context) == telegram.AWAITING_REVIEW
    message.reply_html.assert_awaited_once()
    rendered = message.reply_html.await_args.args[0]
    keyboard = message.reply_html.await_args.kwargs['reply_markup'].inline_keyboard
    actions = {button.text for row in keyboard for button in row}
    if paper_only:
        assert 'حالة ورقية، تُحفظ دون نشر في القنوات.' in rendered
        assert 'حالة ورقية' in rendered
        assert 'اعتماد ونشر' not in rendered
        assert '✅ حفظ الحالة الورقية' in actions
        assert '✅ اعتماد ونشر' not in actions and '📢 اختيار القنوات' not in actions
    else:
        assert 'معاينة واحدة' in rendered and 'يُضاف عند التسليم' in rendered
        assert 'حالة ورقية' not in rendered
        assert '✅ اعتماد ونشر' in actions and '📢 اختيار القنوات' in actions
    assert db.query(Recommendation).count() == db.query(PublicationDelivery).count() == 0


@pytest.mark.asyncio
async def test_storage_writer_requires_core_admission(review):
    from tests.test_webapp_analyst_preview_confirm import _creation_service
    from capitalguard.infrastructure.db.models import Recommendation, PublicationDelivery

    draft, _, _, db = review
    service = _creation_service(with_outbox=True)
    with pytest.raises(RecommendationValidationError, match='verified recommendation preview'):
        await service.create_and_publish_recommendation_async(str(ACTOR), db, **draft)
    assert db.query(Recommendation).count() == db.query(PublicationDelivery).count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('mode,raw', [
    ('guided', '100 95 110@100'),
    ('rec', 'BTCUSDT LONG 100 95 110@100'),
    ('editor', 'Asset: BTCUSDT\nSide: LONG\nMarket: Spot\nEntry: 100\nSL: 95\nTPs: 110@100\nNotes: fixture'),
    ('text_signal', 'BTCUSDT LONG Spot LIMIT\nEntry: 100\nStop: 95\nTarget: 110 (100%)'),
])
async def test_private_authoring_routes_reach_one_review_then_persist(mode, raw, review, monkeypatch):
    from contextlib import nullcontext
    from inspect import unwrap
    from unittest.mock import Mock
    from capitalguard.infrastructure.db.models import PublicationDelivery, Recommendation, WebCommandAudit
    from capitalguard.infrastructure.db.repository import UserRepository
    from capitalguard.interfaces.telegram import text_signal_handler as tsh
    from tests.test_webapp_analyst_preview_confirm import _creation_service

    _, _, _, db = review
    analyst = UserRepository(db).find_by_telegram_id(ACTOR)
    actor = SimpleNamespace(id=ACTOR, is_bot=False)
    chat = SimpleNamespace(type='private')
    message = SimpleNamespace(text=raw, message_id=7, chat_id=ACTOR, chat=chat, from_user=actor,
                              date=datetime.now(timezone.utc), reply_text=AsyncMock(),
                              reply_html=AsyncMock(return_value=SimpleNamespace(message_id=8)))
    update = SimpleNamespace(message=message, effective_message=message, effective_user=actor,
                             callback_query=None, effective_chat=chat)
    service = _creation_service(with_outbox=True)
    service.schedule_activation_after_commit = Mock()
    monkeypatch.setattr(telegram, 'get_service', lambda _, name, _type: service if name == 'creation_service'
                        else service.price_service)
    monkeypatch.setattr(telegram, 'handle_timeout', AsyncMock(return_value=False))
    monkeypatch.setattr(telegram, 'independent_read_session', lambda: nullcontext(db))
    monkeypatch.setattr(tsh, '_resolve_db_user', lambda _: analyst)
    context = SimpleNamespace(user_data={})
    if mode == 'guided':
        context.user_data[telegram.DRAFT_KEY] = dict(asset='BTCUSDT', market='Futures', side='LONG', order_type='LIMIT')
        await telegram.prices_handler(update, context)
    elif mode == 'text_signal':
        result = SimpleNamespace(stage=True, data=dict(asset='BTCUSDT', side='LONG', entry=100,
                                 market='SPOT', order_type='LIMIT',
                                 stop_loss=95, targets=[dict(price=110, close_percent=100)]))
        monkeypatch.setattr(tsh, 'read_signal_text', AsyncMock(return_value=result))
        await unwrap(telegram.received_signal_text)(update, context, db_session=db, db_user=analyst)
    else:
        context.user_data[telegram.DRAFT_KEY] = {'input_mode': mode}
        await telegram.received_text_input(update, context)
    first_review = tsh.get_preview(context)
    assert first_review and first_review['asset'] == 'BTCUSDT'
    assert db.query(Recommendation).count() == 0
    # The approve press comes from the preview card itself (reply id 8),
    # whose displayed version the server recorded at send.
    card = SimpleNamespace(message_id=8, chat_id=ACTOR, chat=chat, from_user=actor,
                           reply_text=AsyncMock(), reply_html=message.reply_html)
    query = SimpleNamespace(id='fixture-query', data=f"txtrec:ok:{first_review['pid']}", from_user=actor,
                            answer=AsyncMock(), message=card, edit_message_text=AsyncMock())
    update.callback_query, update.message = query, None
    assert await unwrap(telegram.text_signal_approve_entry)(update, context, db_session=db, db_user=analyst) == telegram.AWAITING_REVIEW
    draft = context.user_data[telegram.DRAFT_KEY]
    assert draft[FIXED_REVIEW_KEY]['preview']['asset'] == 'BTCUSDT'
    assert db.query(Recommendation).count() == 0
    query.data = telegram.CallbackBuilder.create(telegram.CallbackNamespace.RECOMMENDATION, 'publish', draft['token'][:12])
    assert await unwrap(telegram.review_handler)(update, context, db_session=db, db_user=analyst) == telegram.ConversationHandler.END
    assert db.query(Recommendation).count() == db.query(WebCommandAudit).count() == db.query(PublicationDelivery).count() == 1
    service.schedule_activation_after_commit.assert_called_once()
    assert not service.notifier.mock_calls
