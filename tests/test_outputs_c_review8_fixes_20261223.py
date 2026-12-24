"""Reviewer HOLD (eighth review) fixes for outputs-C at 054f3555.

Normal (successful-deposit) analyst-edit grouping slid its window:
edits at 0/40/80 seconds merged pairwise against the surviving
notice's latest edit, so all three left in one notice spanning
80 seconds, while recovery of the same facts produced two notices.

One anchored window now governs both paths: a group is anchored at
its earliest edit, an edit joins only while the group's whole span
stays inside 60 seconds, and the group is due 60 seconds after its
anchor — never 60 seconds after its latest edit. The same partition
results whether deposits succeed, fail and recover, or mix.
"""
from datetime import datetime, timedelta, timezone
from itertools import permutations

import pytest

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.infrastructure.db.models import (
    PublicationDelivery, RecommendationEvent)
from tests.test_outputs_c_review_fixes_20261223 import (
    ANALYST_CHAT, _publish, scene)  # noqa: F401
from tests.test_outputs_c_review7_fixes_20261223 import (
    _EDITS, _assert_groups, _private_texts)


async def _stage_edits(scene, *, offsets, fail_first_private=False):
    """Stage one analyst edit per offset (seconds from a base ten
    minutes ago) through the real lifecycle path. Deposits succeed
    unless ``fail_first_private`` makes only the first private deposit
    fail, leaving its durable intent for recovery."""
    await _publish(scene)
    life = LifecycleService(repo=scene.repo, notifier=scene.notifier,
                            outbox_service=scene.outbox)
    life.alert_service = None
    base = datetime.now(timezone.utc) - timedelta(minutes=10)
    if fail_first_private:
        original = scene.outbox.enqueue_operation
        state = {'failed': False}

        def boom(session, recommendation_id, channel_ids, operation,
                 event_key, payload=None, **kwargs):
            if operation == 'FOLLOWER_NOTICE' and not state['failed']:
                state['failed'] = True
                raise RuntimeError('analyst private insert failed')
            return original(session, recommendation_id, channel_ids,
                            operation, event_key, payload=payload, **kwargs)

        scene.outbox.enqueue_operation = boom
    try:
        for offset, (field, label, before, after) in zip(offsets, _EDITS):
            scene.db.add(RecommendationEvent(
                recommendation_id=scene.rec.id, event_type='SL_UPDATED',
                event_data={'field': field},
                event_timestamp=base + timedelta(seconds=offset)))
            scene.db.flush()
            await life.notify_reply(
                scene.rec.id,
                f'✏️ #BTCUSDT LONG — {label} من {before} إلى {after}',
                scene.db, notice_kind='analyst_edit',
                edits=[{'field': field, 'label': label,
                        'before': before, 'after': after}])
    finally:
        if fail_first_private:
            scene.outbox.enqueue_operation = original
    scene.db.expire_all()
    return base


def _private_rows(scene):
    # Lifecycle/edit rows only: the D publish receipt (notice_kind
    # 'publish_receipt') is a separate private notice, counted in D.
    return [row for row in scene.db.query(PublicationDelivery).filter_by(
        recommendation_id=scene.rec.id, telegram_channel_id=ANALYST_CHAT,
        operation='FOLLOWER_NOTICE').order_by(PublicationDelivery.id).all()
        if (row.payload_json or {}).get('notice_kind') != 'publish_receipt']


@pytest.mark.asyncio
async def test_successful_deposits_0_40_80_two_notices_no_manual_due(scene):
    base = await _stage_edits(scene, offsets=[0, 40, 80])
    pending = [row for row in _private_rows(scene) if row.status == 'PENDING']
    # Anchored at the earliest edit of each group: due anchor+60,
    # so the first group is due at base+60 — the 40-second edit did
    # not push it to base+100, and the 80-second edit starts its own
    # group instead of joining a notice spanning 80 seconds.
    dues = sorted(
        row.next_attempt_at.replace(tzinfo=timezone.utc) for row in pending)
    assert dues == [base + timedelta(seconds=60),
                    base + timedelta(seconds=140)]
    # No manual advancing of next_attempt_at: the anchored dues are
    # already past, so one ordinary sweep sends both groups.
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    _assert_groups(_private_texts(scene), [(0, 1), (2,)])
    channel_texts = [call.args[2] for call in
                     scene.notifier.post_notification_reply.await_args_list]
    _assert_groups(channel_texts, [(0, 1), (2,)])
    assert sorted(row.status for row in _private_rows(scene)) == [
        'FAILED', 'SENT', 'SENT']
    await scene.outbox.process_due_once()
    assert len(_private_texts(scene)) == 2  # nothing more, ever


@pytest.mark.asyncio
async def test_successful_deposits_longer_chain_anchored_pairs(scene):
    await _stage_edits(scene, offsets=[0, 40, 80, 120, 160])
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    _assert_groups(_private_texts(scene), [(0, 1), (2, 3), (4,)])
    channel_texts = [call.args[2] for call in
                     scene.notifier.post_notification_reply.await_args_list]
    _assert_groups(channel_texts, [(0, 1), (2, 3), (4,)])
    assert sorted(row.status for row in _private_rows(scene)) == [
        'FAILED', 'FAILED', 'SENT', 'SENT', 'SENT']


@pytest.mark.asyncio
async def test_first_deposit_fails_rest_succeed_same_partition(scene):
    """Mixed path: the 0-second edit's private deposit fails while
    40/80 save normally and group together; recovery of the first
    edit must regroup to the same anchored partition as the
    all-successful path — (0,40) and (80) — not leave (0) beside
    (40,80), and lose nothing."""
    await _stage_edits(scene, offsets=[0, 40, 80], fail_first_private=True)
    assert sorted(row.status for row in _private_rows(scene)) == [
        'FAILED', 'PENDING']
    fresh = PublicationOutboxService(scene.repo, scene.notifier)
    await fresh.process_due_once()  # recovers the intent, sends due groups
    scene.db.expire_all()
    _assert_groups(_private_texts(scene), [(0, 1), (2,)])
    assert sorted(row.status for row in _private_rows(scene)) == [
        'FAILED', 'SENT', 'SENT']
    await fresh.process_due_once()
    assert len(_private_texts(scene)) == 2


@pytest.mark.asyncio
async def test_first_deposit_fails_longer_chain_same_partition(scene):
    await _stage_edits(scene, offsets=[0, 40, 80, 120, 160],
                       fail_first_private=True)
    fresh = PublicationOutboxService(scene.repo, scene.notifier)
    await fresh.process_due_once()
    scene.db.expire_all()
    _assert_groups(_private_texts(scene), [(0, 1), (2, 3), (4,)])
    assert sorted(row.status for row in _private_rows(scene)) == [
        'FAILED', 'FAILED', 'SENT', 'SENT', 'SENT']
    await fresh.process_due_once()
    assert len(_private_texts(scene)) == 3


@pytest.mark.parametrize('arrival', list(permutations(range(3))))
def test_partition_independent_of_arrival_order(scene, arrival):
    """Every arrival order of the 0/40/80 edits — successful,
    recovered, or mixed in any interleaving — leaves the same two
    pending groups anchored at 0 and 80."""
    base = datetime.now(timezone.utc) - timedelta(minutes=10)
    for index in arrival:
        offset = (0, 40, 80)[index]
        field, label, before, after = _EDITS[index]
        scene.outbox.enqueue_private_notice(
            scene.db, recipient_chat_id=ANALYST_CHAT,
            text=f'✏️ #BTCUSDT LONG — {label} من {before} إلى {after}',
            event_key=f'edit8:arrival:{field}',
            recommendation_id=scene.rec.id,
            payload={'supersede_scope': f'analyst-edit:{scene.rec.id}',
                     'notice_kind': 'analyst_edit',
                     'notice_event_seq': 100 * (index + 1),
                     'notice_event_at': (base + timedelta(
                         seconds=offset)).isoformat(),
                     'edits': [{'field': field, 'label': label,
                                'before': before, 'after': after}]})
    scene.db.commit()
    scene.db.expire_all()
    pending = [row for row in _private_rows(scene) if row.status == 'PENDING']
    _assert_groups([row.payload_json['text'] for row in pending],
                   [(0, 1), (2,)])
    dues = sorted(row.next_attempt_at.replace(tzinfo=timezone.utc)
                  for row in pending)
    assert dues == [base + timedelta(seconds=60),
                    base + timedelta(seconds=140)]


def test_longer_chain_reverse_arrival_same_partition(scene):
    base = datetime.now(timezone.utc) - timedelta(minutes=10)
    for index in (4, 3, 2, 1, 0):
        offset = 40 * index
        field, label, before, after = _EDITS[index]
        scene.outbox.enqueue_private_notice(
            scene.db, recipient_chat_id=ANALYST_CHAT,
            text=f'✏️ #BTCUSDT LONG — {label} من {before} إلى {after}',
            event_key=f'edit8:reverse:{field}',
            recommendation_id=scene.rec.id,
            payload={'supersede_scope': f'analyst-edit:{scene.rec.id}',
                     'notice_kind': 'analyst_edit',
                     'notice_event_seq': 100 * (index + 1),
                     'notice_event_at': (base + timedelta(
                         seconds=offset)).isoformat(),
                     'edits': [{'field': field, 'label': label,
                                'before': before, 'after': after}]})
    scene.db.commit()
    scene.db.expire_all()
    pending_texts = [row.payload_json['text'] for row in _private_rows(scene)
                     if row.status == 'PENDING']
    _assert_groups(pending_texts, [(0, 1), (2, 3), (4,)])


@pytest.mark.parametrize('offsets,groups', [
    ([0, 60], [(0, 1)]),        # exactly at the anchor bound: joins
    ([0, 61], [(0,), (1,)]),    # one second past it: separate
    ([0, 60, 61], [(0, 1), (2,)]),
])
def test_anchor_bound_is_exactly_sixty_seconds(scene, offsets, groups):
    base = datetime.now(timezone.utc) - timedelta(minutes=10)
    for index, offset in enumerate(offsets):
        field, label, before, after = _EDITS[index]
        scene.outbox.enqueue_private_notice(
            scene.db, recipient_chat_id=ANALYST_CHAT,
            text=f'✏️ #BTCUSDT LONG — {label} من {before} إلى {after}',
            event_key=f'edit8:{field}', recommendation_id=scene.rec.id,
            payload={'supersede_scope': f'analyst-edit:{scene.rec.id}',
                     'notice_kind': 'analyst_edit',
                     'notice_event_seq': 100 * (index + 1),
                     'notice_event_at': (base + timedelta(
                         seconds=offset)).isoformat(),
                     'edits': [{'field': field, 'label': label,
                                'before': before, 'after': after}]})
    scene.db.commit()
    scene.db.expire_all()
    pending_texts = [row.payload_json['text'] for row in _private_rows(scene)
                     if row.status == 'PENDING']
    _assert_groups(pending_texts, groups)
