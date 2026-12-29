"""Reviewer item 27 repeat (2026-12-29 07:48 UTC): the replacement
card's channel link pointed at the deleted original message, and the
activation notice stayed standing.

Root causes proven in code: a REPLACE card was rendered with the
standing (original) message id, so its private-channel link named the
message neutralization then deletes, and no channel-link UPDATE was
enqueued for REPLACE as it is for CREATE. The repost announcement that
replaces the live event was silently dropped for PLAN recommendations
(the plan gate refuses a REPLY without plan_event_id) and predecessor
resolution skipped plan steps, so the activation notice had no
successor to delete it. Plan steps among themselves still keep each
other standing (the original item-27 fix); only the repost
announcement replaces the standing notice.
"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.identity_service import IdentityService
from capitalguard.application.services.publication_outbox_service import (
    PublicationOutboxService)
from capitalguard.domain.entry_plan import EntryPlan
from capitalguard.infrastructure.db.models import (
    OrderTypeEnum, PublicationDelivery, PublishedMessage, Recommendation,
    RecommendationEvent, RecommendationStatusEnum)
from capitalguard.infrastructure.db.repository import RecommendationRepository

CHANNEL = -1001234567890
REVISION = 'telegram-plan:zone-fixture'
ORIGINAL = 501
REPLACEMENT = 900


@contextmanager
def _scope(session):
    yield session


@pytest.fixture
def scene(db_session, monkeypatch):
    IdentityService.ensure_channel_catalog(
        db_session, CHANNEL, title='قناة الاختبار')
    rec = Recommendation(
        analyst_id=1, asset='ETHUSDT', side='LONG', entry=Decimal('2000'),
        stop_loss=Decimal('1900'),
        targets=[{'price': '2200', 'close_percent': 100.0}],
        status=RecommendationStatusEnum.ACTIVE,
        order_type=OrderTypeEnum.LIMIT, market='Futures', is_shadow=False,
        native_order_kind='PLAN', native_acceptance_revision=REVISION,
        entry_plan_terms=EntryPlan.from_terms(
            [{'price': 1980, 'price_to': 2000, 'weight': 100}]).as_terms(),
    )
    db_session.add(rec)
    db_session.flush()
    repo = RecommendationRepository()
    notifier = MagicMock()
    notifier.bot_username = 'Synthetic'
    notifier.post_to_channel = AsyncMock(return_value=(CHANNEL, ORIGINAL))
    notifier.edit_recommendation_card_by_ids = AsyncMock(return_value=True)
    notifier.delete_channel_message = AsyncMock(return_value=True)
    monkeypatch.setattr(
        'capitalguard.application.services.publication_outbox_service.session_scope',
        lambda: _scope(db_session))
    outbox = PublicationOutboxService(repo, notifier)
    create, = outbox.enqueue_create_deliveries(db_session, rec.id, [CHANNEL])
    db_session.commit()
    return SimpleNamespace(db=db_session, rec=rec, repo=repo,
                           notifier=notifier, outbox=outbox, create=create)


def _entity(scene):
    return scene.repo._to_entity(scene.rec)


def _plan_notice(scene, event_type, effect, position):
    row = RecommendationEvent(
        recommendation_id=scene.rec.id, event_type=event_type,
        event_data={'mode': 'NATIVE_PLAN', 'revision': REVISION,
                    'funded_share': '100',
                    'plan_effect': {**effect, 'position': position}})
    scene.db.add(row)
    scene.db.flush()
    notice, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], 'REPLY',
        f'plan-event:{row.id}', {'plan_event_id': row.id})
    scene.db.commit()
    return notice


def _rows(scene, operation):
    return scene.db.query(PublicationDelivery).filter_by(
        recommendation_id=scene.rec.id, operation=operation).order_by(
        PublicationDelivery.id).all()


async def _publish_with_activation(scene):
    assert (await scene.outbox._deliver_one(
        scene.create.id, _entity(scene)))['bucket'] == 'success'
    activation = _plan_notice(
        scene, 'ACTIVATED', {'kind': 'FILL', 'leg': 0, 'price': '2000'}, 0)
    scene.notifier.post_notification_reply = AsyncMock(return_value=601)
    assert (await scene.outbox._deliver_one(
        activation.id, _entity(scene)))['bucket'] == 'success'
    return activation


@pytest.mark.asyncio
async def test_replacement_card_link_is_live_and_activation_replaced(scene):
    activation = await _publish_with_activation(scene)
    # A second standing plan step: the repost announcement is the one
    # live event, so no earlier standing notice may remain deletable.
    fill = _plan_notice(
        scene, 'ENTRY_LEG_FILLED', {'kind': 'FILL', 'leg': 1, 'price': '1990'}, 1)
    scene.notifier.post_notification_reply = AsyncMock(return_value=602)
    assert (await scene.outbox._deliver_one(
        fill.id, _entity(scene)))['bucket'] == 'success'
    scene.notifier.delete_channel_message.assert_not_awaited()

    replacement = scene.outbox._enqueue_replacement(
        scene.db, scene.create, reason='card_unavailable', announce=True)
    scene.db.commit()
    scene.notifier.post_to_channel = AsyncMock(
        return_value=(CHANNEL, REPLACEMENT))
    assert (await scene.outbox._deliver_one(
        replacement.id, _entity(scene)))['bucket'] == 'success'

    # The replacement card never links to the original it replaces
    # (neutralization deletes that message right after).
    post_kwargs = scene.notifier.post_to_channel.await_args.kwargs
    assert not (post_kwargs.get('channel_url') or '').endswith(f'/{ORIGINAL}')
    assert post_kwargs.get('channel_url') is None
    published = scene.db.query(PublishedMessage).filter_by(
        recommendation_id=scene.rec.id).one()
    assert published.telegram_message_id == REPLACEMENT
    deleted = [call.args[1] for call in
               scene.notifier.delete_channel_message.await_args_list]
    assert ORIGINAL in deleted

    # A channel-link UPDATE edits the replacement card itself so its
    # channel name links to the live message.
    updates = [row for row in _rows(scene, 'UPDATE')
               if row.idempotency_key.endswith(f'channel-link:{replacement.id}')]
    assert len(updates) == 1
    assert (await scene.outbox._deliver_one(
        updates[0].id, _entity(scene)))['bucket'] == 'success'
    edit_args = scene.notifier.edit_recommendation_card_by_ids.await_args
    assert edit_args.args[:2] == (CHANNEL, REPLACEMENT)
    assert edit_args.kwargs['channel_url'].endswith(f'/{REPLACEMENT}')

    # The repost announcement exists for a PLAN recommendation, replies
    # to the new card, and deletes the standing activation/fill notices.
    reposts = [row for row in _rows(scene, 'REPLY')
               if row.idempotency_key.endswith(f'repost:{replacement.id}')]
    assert len(reposts) == 1
    assert reposts[0].payload_json['lifecycle_reply_to'] == REPLACEMENT
    scene.notifier.post_notification_reply = AsyncMock(return_value=603)
    assert (await scene.outbox._deliver_one(
        reposts[0].id, _entity(scene)))['bucket'] == 'success'
    deleted = [call.args[1] for call in
               scene.notifier.delete_channel_message.await_args_list]
    assert 601 in deleted and 602 in deleted
    assert reposts[0].payload_json['previous_live_outcome'] == 'deleted'
    assert activation.status == 'SENT'  # record stands; message deleted


@pytest.mark.asyncio
async def test_repost_keeps_activation_when_delete_refused(scene):
    await _publish_with_activation(scene)
    replacement = scene.outbox._enqueue_replacement(
        scene.db, scene.create, reason='card_unavailable', announce=True)
    scene.db.commit()
    scene.notifier.post_to_channel = AsyncMock(
        return_value=(CHANNEL, REPLACEMENT))

    async def delete(chat_id, message_id):
        return message_id != 601  # activation delete refused by Telegram

    scene.notifier.delete_channel_message = AsyncMock(side_effect=delete)
    assert (await scene.outbox._deliver_one(
        replacement.id, _entity(scene)))['bucket'] == 'success'
    repost, = [row for row in _rows(scene, 'REPLY')
               if row.idempotency_key.endswith(f'repost:{replacement.id}')]
    scene.notifier.post_notification_reply = AsyncMock(return_value=603)
    assert (await scene.outbox._deliver_one(
        repost.id, _entity(scene)))['bucket'] == 'success'
    # Face 2k: what cannot be deleted stays naturally, no alarm raised.
    assert repost.payload_json['previous_live_outcome'] == 'kept_delete_refused'
    assert _rows(scene, 'DELIVERY_ALERT') == []


@pytest.mark.asyncio
async def test_recovered_replacement_enqueues_link_update_and_repost(scene):
    await _publish_with_activation(scene)
    replacement = scene.outbox._enqueue_replacement(
        scene.db, scene.create, reason='card_unavailable', announce=True)
    replacement.status = 'PROCESSING'
    replacement.attempts = 1
    replacement.payload_json = {
        **replacement.payload_json,
        'telegram_accepted': {'message_id': REPLACEMENT,
                              'reply_message_id': None,
                              'at': datetime.now(timezone.utc).isoformat()}}
    replacement.updated_at = datetime.now(timezone.utc) - timedelta(seconds=601)
    scene.db.commit()

    assert scene.outbox.recover_stale_processing() == 1
    assert replacement.status == 'SENT'
    assert any(row.idempotency_key.endswith(f'channel-link:{replacement.id}')
               for row in _rows(scene, 'UPDATE'))
    assert any(row.idempotency_key.endswith(f'repost:{replacement.id}')
               for row in _rows(scene, 'REPLY'))
