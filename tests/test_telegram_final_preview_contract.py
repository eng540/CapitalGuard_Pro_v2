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
        if 'الملاحظات (' in msg and display_fails:
            raise RuntimeError('fixture delivery failure')
        calls.append(('notes', msg))

    async def html(msg, **kwargs):
        calls.append(('card', kwargs['reply_markup']))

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
        assert state == telegram.AWAITING_REVIEW and calls[-1][0] == 'card'
        assert all(kind == 'notes' for kind, _ in calls[:-1])
        assert ''.join(msg.split('\n', 1)[1] for _, msg in calls[:-1]) == draft['notes']
        envelope = draft[FIXED_REVIEW_KEY]
        assert envelope['preview']['notes'] == draft['notes']
        binding.verify_recommendation_preview(settings.API_KEY, envelope['preview_token'], ACTOR, draft)


@pytest.mark.asyncio
async def test_storage_writer_requires_core_admission(review):
    from tests.test_webapp_analyst_preview_confirm import _creation_service
    from capitalguard.infrastructure.db.models import Recommendation, PublicationDelivery

    draft, _, _, db = review
    service = _creation_service(with_outbox=True)
    with pytest.raises(RecommendationValidationError, match='verified recommendation preview'):
        await service.create_and_publish_recommendation_async(str(ACTOR), db, **draft)
    assert db.query(Recommendation).count() == db.query(PublicationDelivery).count() == 0
