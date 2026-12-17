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
def review(monkeypatch):
    monkeypatch.setattr(settings, 'API_KEY', 'fixture-preview-key')
    clock = SimpleNamespace(time=lambda: NOW)
    monkeypatch.setattr(binding, 'time', clock)
    payload = {'asset': 'BTCUSDT', 'market': 'Futures', 'side': 'LONG', 'order_type': 'LIMIT',
               'entry': Decimal('100'), 'stop_loss': Decimal('90'), 'notes': 'reviewed', 'leverage_x': 2,
               'targets': [{'price': Decimal('110'), 'close_percent': 60},
                           {'price': Decimal('115'), 'close_percent': 40}], 'target_channel_ids': {101}}
    envelope = binding.bind_analyst_preview(settings.API_KEY, ACTOR, payload, {'order_type': 'LIMIT', 'entry': '100'})
    draft = {**payload, 'token': 'current-ui-revision', FIXED_REVIEW_KEY: {**envelope, 'revision': 'current-ui-revision'}}
    writer = SimpleNamespace(create_and_publish_recommendation_async=AsyncMock(return_value=(object(), {})))
    return draft, writer, clock


@pytest.mark.asyncio
@pytest.mark.parametrize(('field', 'value'), [
    ('asset', 'ETHUSDT'), ('side', 'SHORT'), ('market', 'Spot'), ('order_type', 'STOP_MARKET'),
    ('entry', Decimal('101')), ('stop_loss', Decimal('89')), ('notes', 'updated'), ('leverage_x', 3),
    ('targets', [{'price': Decimal('111'), 'close_percent': 60}, {'price': Decimal('115'), 'close_percent': 40}]),
    ('targets', [{'price': Decimal('110'), 'close_percent': 55}, {'price': Decimal('115'), 'close_percent': 45}]),
    ('target_channel_ids', {102}), ('entry_plan_terms', {'legs': [{'price': '100'}]}),
])
async def test_changed_fixed_terms_require_fresh_approval(review, field, value):
    draft, writer, _ = review
    with pytest.raises(RecommendationValidationError, match='signed preview'):
        await telegram._save_reviewed_draft(writer, str(ACTOR), object(), {**draft, field: value})
    writer.create_and_publish_recommendation_async.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['missing', 'expired', 'actor', 'revision'])
async def test_fixed_confirmation_requires_fresh_actor_bound_proof(review, reason):
    draft, writer, clock = review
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
        await telegram._save_reviewed_draft(writer, str(actor), object(), draft)
    writer.create_and_publish_recommendation_async.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['guided', 'rec', 'editor', 'text_signal'])
async def test_matching_fixed_confirmation_reaches_existing_writer(review, mode):
    draft, writer, _ = review
    await telegram._save_reviewed_draft(writer, str(ACTOR), object(), {**draft, 'input_mode': mode})
    writer.create_and_publish_recommendation_async.assert_awaited_once()


@pytest.mark.asyncio
async def test_direct_core_first_confirm_rejects_expired_review_before_writer(review, monkeypatch):
    from capitalguard.application.services.web_command_service import WebCommandError, WebCommandService

    draft, writer, clock = review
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
