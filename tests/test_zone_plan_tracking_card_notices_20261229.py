"""Reviewer items 26+27: zone-plan evidence recovery, card edit, notices.

Plan event notices are an ordered sequence that publishes every step;
they are not the scalar one-live-event notice and must never delete
their predecessor. A held plan's recovery attempt is spent only when
the transport accepts the resync. A plan card UPDATE whose published
binding is stale/missing repairs from the standing sent card instead
of failing until the edit bound replaces the card.
"""
from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.native_stage_b_recovery import (
    BoundedLivePlanEvidence, LivePlanEvidenceRegistry)
from capitalguard.application.services.publication_outbox_service import (
    PublicationOutboxService)
from capitalguard.domain.entry_plan import EntryPlan
from capitalguard.infrastructure.db.models import (
    OrderTypeEnum, PublicationDelivery, PublishedMessage, Recommendation,
    RecommendationEvent, RecommendationStatusEnum)
from capitalguard.infrastructure.db.repository import RecommendationRepository
from capitalguard.infrastructure.market.ws_client import BinanceWSClient

CHANNEL = -1001
REVISION = 'telegram-plan:zone-fixture'


@contextmanager
def _scope(session):
    yield session


def _zone_rec(session):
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
    session.add(rec)
    session.flush()
    return rec


def _plan_event(session, rec, event_type, effect, position):
    row = RecommendationEvent(
        recommendation_id=rec.id, event_type=event_type,
        event_data={'mode': 'NATIVE_PLAN', 'revision': REVISION,
                    'funded_share': '100',
                    'plan_effect': {**effect, 'position': position}})
    session.add(row)
    session.flush()
    return row


def _outbox(session, monkeypatch):
    repo = RecommendationRepository()
    notifier = MagicMock()
    notifier.bot_username = 'Synthetic'
    notifier.post_to_channel = AsyncMock(return_value=(CHANNEL, 501))
    notifier.edit_recommendation_card_by_ids = AsyncMock(return_value=True)
    notifier.delete_channel_message = AsyncMock(return_value=True)
    monkeypatch.setattr(
        'capitalguard.application.services.publication_outbox_service.session_scope',
        lambda: _scope(session))
    return repo, notifier, PublicationOutboxService(repo, notifier)


@pytest.mark.asyncio
async def test_plan_event_notices_persist_and_never_delete_predecessor(
        db_session, monkeypatch):
    rec = _zone_rec(db_session)
    repo, notifier, outbox = _outbox(db_session, monkeypatch)
    create, = outbox.enqueue_create_deliveries(db_session, rec.id, [CHANNEL])
    assert (await outbox._deliver_one(create.id, repo._to_entity(rec)))['bucket'] == 'success'

    activated = _plan_event(db_session, rec, 'ACTIVATED',
                            {'kind': 'FILL', 'leg': 0, 'price': '2000'}, 0)
    stopped = _plan_event(db_session, rec, 'FINAL_CLOSE',
                          {'kind': 'STOP', 'price': '1900'}, 1)
    replies = []
    for event in (activated, stopped):
        row, = outbox.enqueue_operation(
            db_session, rec.id, [CHANNEL], 'REPLY',
            f'plan-event:{event.id}', {'plan_event_id': event.id})
        replies.append(row)
    # Ordered plan steps carry the card pin but no predecessor link.
    for row in replies:
        assert row.payload_json['lifecycle_reply_to'] == 501
        assert row.payload_json['lifecycle_reply_create_id'] == create.id
        assert 'previous_live_delivery_id' not in row.payload_json
        assert 'previous_live_message_id' not in row.payload_json

    notifier.post_notification_reply = AsyncMock(side_effect=[601, 602])
    for row in replies:
        assert (await outbox._deliver_one(row.id, repo._to_entity(rec)))['bucket'] == 'success'
    # Activation notice survives the stop notice; nothing was deleted.
    notifier.delete_channel_message.assert_not_awaited()
    assert [c.kwargs for c in notifier.post_notification_reply.await_args_list] == [
        {'require_reply': True}, {'require_reply': True}]
    # Maintenance must not schedule predecessor deletion for plan steps
    # even if a legacy row carries a previous-live link.
    legacy = replies[1]
    legacy.payload_json = {**legacy.payload_json,
                           'previous_live_delivery_id': replies[0].id,
                           'previous_live_message_id': 601}
    db_session.flush()
    delete_ids, _ = outbox._maintenance()
    assert legacy.id not in delete_ids
    await outbox._delete_previous_live(legacy.id)
    notifier.delete_channel_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_plan_card_update_repairs_stale_published_binding(
        db_session, monkeypatch):
    rec = _zone_rec(db_session)
    repo, notifier, outbox = _outbox(db_session, monkeypatch)
    create, = outbox.enqueue_create_deliveries(db_session, rec.id, [CHANNEL])
    assert (await outbox._deliver_one(create.id, repo._to_entity(rec)))['bucket'] == 'success'
    # Stale binding: points at a message that is not the standing card.
    published = db_session.query(PublishedMessage).filter_by(
        recommendation_id=rec.id, telegram_channel_id=CHANNEL).one()
    published.telegram_message_id = 999
    db_session.flush()

    edit, = outbox.enqueue_operation(db_session, rec.id, [CHANNEL], 'UPDATE', 'activated')
    result = await outbox._deliver_one(edit.id, repo._to_entity(rec))
    assert result['bucket'] == 'success'
    # Edited the standing card (501), never replaced it.
    assert notifier.edit_recommendation_card_by_ids.await_args.args[:2] == (CHANNEL, 501)
    assert notifier.edit_recommendation_card_by_ids.await_args.kwargs['plan_delivery_id'] == create.id
    assert notifier.edit_recommendation_card_by_ids.await_args.kwargs['channel_url'].endswith('/501')
    db_session.refresh(published)
    assert published.telegram_message_id == 501


@pytest.mark.asyncio
async def test_plan_card_update_repairs_missing_published_binding(
        db_session, monkeypatch):
    rec = _zone_rec(db_session)
    repo, notifier, outbox = _outbox(db_session, monkeypatch)
    create, = outbox.enqueue_create_deliveries(db_session, rec.id, [CHANNEL])
    assert (await outbox._deliver_one(create.id, repo._to_entity(rec)))['bucket'] == 'success'
    db_session.query(PublishedMessage).filter_by(
        recommendation_id=rec.id, telegram_channel_id=CHANNEL).delete()
    db_session.flush()

    edit, = outbox.enqueue_operation(db_session, rec.id, [CHANNEL], 'UPDATE', 'activated')
    result = await outbox._deliver_one(edit.id, repo._to_entity(rec))
    assert result['bucket'] == 'success'
    assert notifier.edit_recommendation_card_by_ids.await_args.args[:2] == (CHANNEL, 501)
    published = db_session.query(PublishedMessage).filter_by(
        recommendation_id=rec.id, telegram_channel_id=CHANNEL).one()
    assert published.telegram_message_id == 501


def _held_registry():
    registry = LivePlanEvidenceRegistry()
    owner = BoundedLivePlanEvidence('Futures', 'ETHUSDT', '1m')
    owner.held_reason = 'PLAN_INDIVIDUAL_SEQUENCE_GAP'
    registry._owners[('Futures', 'ETHUSDT', None)] = owner
    return registry, owner


def test_held_recovery_attempt_spent_only_on_acceptance():
    registry, owner = _held_registry()
    owner._points[10] = object()  # retained tail seq 10
    for _ in range(5):
        requests = registry.held_recovery_requests()
        assert len(requests) == 1
        market, symbol, tail = requests[0][:3]
        assert (market, symbol, tail) == ('Futures', 'ETHUSDT', 10)
    # Five unaccepted requests spent nothing; three accepted exhaust.
    for _ in range(3):
        registry.note_recovery_accepted('Futures', 'ETHUSDT', None, 10,
                                        'PLAN_INDIVIDUAL_SEQUENCE_GAP')
    assert registry.held_recovery_requests() == []
    # A changed signature (new tail/reason) earns a fresh bounded budget.
    owner._points[11] = object()
    assert len(registry.held_recovery_requests()) == 1


def test_force_resync_from_reports_only_accepted_cycles():
    client = BinanceWSClient.__new__(BinanceWSClient)
    client._removed_symbols = set()
    client._last_agg_id = {'ETHUSDT': 50}
    client._backfill_running = {'ETHUSDT'}
    client._resync_buffers = {}
    client._backfill_failures = {}
    client._gap_start_mono = {}
    client._BACKFILL_MAX_FAILURES = 3
    # Backfill already running: refused, cursor untouched.
    assert client.force_resync_from('ETHUSDT', 10) is False
    assert client._last_agg_id['ETHUSDT'] == 50
    # Exhausted retry budget: refused before rewinding the cursor, so a
    # later retry from the same tail is still possible.
    client._backfill_running = set()
    client._backfill_failures = {'ETHUSDT': 3}
    assert client.force_resync_from('ETHUSDT', 10) is False
    assert client._last_agg_id['ETHUSDT'] == 50
    # Accepted: cursor rewound and a covering cycle launched/scheduled.
    client._backfill_failures = {}
    client._start_resync = lambda symbol: 'launched'
    assert client.force_resync_from('ethusdt', 10) is True
    assert client._last_agg_id['ETHUSDT'] == 10
    # A refused start is reported refused, never as acceptance.
    client._last_agg_id = {'ETHUSDT': 50}
    client._start_resync = lambda symbol: False
    assert client.force_resync_from('ETHUSDT', 10) is False


def test_held_recovery_budget_rearms_after_cooldown(monkeypatch):
    import capitalguard.application.services.native_stage_b_recovery as recovery

    registry, owner = _held_registry()
    owner._points[10] = object()
    clock = [1000.0]
    monkeypatch.setattr(recovery.time, 'monotonic', lambda: clock[0])
    for _ in range(3):
        registry.note_recovery_accepted('Futures', 'ETHUSDT', None, 10,
                                        'PLAN_INDIVIDUAL_SEQUENCE_GAP')
    assert registry.held_recovery_requests() == []
    clock[0] += registry.RECOVERY_REARM_SECONDS - 1
    assert registry.held_recovery_requests() == []
    clock[0] += 1
    # Transient REST failure no longer strands the plan forever.
    assert len(registry.held_recovery_requests()) == 1
