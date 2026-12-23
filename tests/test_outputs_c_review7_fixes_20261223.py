"""Reviewer HOLD (seventh review) fixes for outputs-C at 49d56b89.

1) Three analyst edits at 0/40/80 seconds whose private deposits all
   fail: recovery merges the second into the third, and the dropped
   second row must not then block separation of the first — the first
   edit reaches the analyst in its own notice, the second and third
   together. The same no-loss rule holds for a longer chain and when
   the only newer edit inside the window cannot accept a merge (already
   attempted unconfirmed / already sent): edits group, they never
   stale each other into a bare drop.

2) The silent ``except ValueError: pass`` in ``_notice_event_time``
   (B2 guard) is covered by tests/test_b2_swallowed_exceptions.py.
"""
from datetime import datetime, timedelta, timezone

import pytest

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.infrastructure.db.models import (
    PublicationDelivery, RecommendationEvent)
from tests.test_outputs_c_review_fixes_20261223 import (
    ANALYST_CHAT, _publish, scene)  # noqa: F401

# Distinct fields, distinct markers: every edit's content is checkable
# in exactly the notice that carries it.
_EDITS = [
    ('stop_loss', 'عُدّل وقف الخسارة', '95,000', '96,000'),
    ('targets', 'عُدّلت الأهداف', '110,000/120,000', '115,000/120,000'),
    ('entry_price', 'عُدّل سعر الدخول', '100,000', '99,000'),
    ('leverage', 'عُدّلت الرافعة', '10x', '5x'),
    ('position_size', 'عُدّل حجم الصفقة', '2%', '1%'),
]


def _private_texts(scene):
    return [call.args[1] for call in scene.notifier.send_private_text.await_args_list]


async def _edit_deposits_fail(scene, *, offsets):
    """Stage one analyst edit per offset (seconds from a base ten
    minutes ago); every private deposit fails, leaving durable
    intents that a fresh worker then recovers."""
    await _publish(scene)
    life = LifecycleService(repo=scene.repo, notifier=scene.notifier,
                            outbox_service=scene.outbox)
    life.alert_service = None
    original = scene.outbox.enqueue_operation

    def boom(session, recommendation_id, channel_ids, operation, event_key,
             payload=None, **kwargs):
        if operation == 'FOLLOWER_NOTICE':
            raise RuntimeError('analyst private insert failed')
        return original(session, recommendation_id, channel_ids, operation,
                        event_key, payload=payload, **kwargs)

    base = datetime.now(timezone.utc) - timedelta(minutes=10)
    scene.outbox.enqueue_operation = boom
    for offset, (field, label, before, after) in zip(offsets, _EDITS):
        scene.db.add(RecommendationEvent(
            recommendation_id=scene.rec.id, event_type='SL_UPDATED',
            event_data={'field': field},
            event_timestamp=base + timedelta(seconds=offset)))
        scene.db.flush()
        await life.notify_reply(
            scene.rec.id,
            f'✏️ #BTCUSDT LONG — {label} من {before} إلى {after}', scene.db,
            notice_kind='analyst_edit',
            edits=[{'field': field, 'label': label,
                    'before': before, 'after': after}])
    scene.outbox.enqueue_operation = original
    scene.db.expire_all()
    assert scene.db.query(PublicationDelivery).filter_by(
        recommendation_id=scene.rec.id, telegram_channel_id=ANALYST_CHAT,
        operation='FOLLOWER_NOTICE').count() == 0

    fresh = PublicationOutboxService(scene.repo, scene.notifier)
    await fresh.process_due_once()
    scene.db.expire_all()
    for row in scene.db.query(PublicationDelivery).filter_by(
            recommendation_id=scene.rec.id, telegram_channel_id=ANALYST_CHAT,
            operation='FOLLOWER_NOTICE', status='PENDING').all():
        row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    scene.db.commit()
    await fresh.process_due_once()
    scene.db.expire_all()
    return fresh


def _assert_groups(texts, groups):
    """``groups``: list of tuples of edit indexes; each group is one
    notice carrying exactly those edits' markers and no others."""
    assert len(texts) == len(groups), texts
    remaining = list(texts)
    for group in groups:
        match = [text for text in remaining
                 if all(_EDITS[i][1] in text for i in group)
                 and all(_EDITS[i][1] not in text
                         for i in range(len(_EDITS)) if i not in group)]
        assert len(match) == 1, (group, texts)
        remaining.remove(match[0])


@pytest.mark.asyncio
async def test_three_edits_0_40_80_first_separate_second_third_grouped(scene):
    fresh = await _edit_deposits_fail(scene, offsets=[0, 40, 80])
    texts = _private_texts(scene)
    _assert_groups(texts, [(0,), (1, 2)])
    # Before/after values ride with their edit, first edit included.
    first = next(t for t in texts if _EDITS[0][1] in t)
    assert '95,000' in first and '96,000' in first
    grouped = next(t for t in texts if _EDITS[1][1] in t)
    assert '115,000' in grouped and '99,000' in grouped
    notices = scene.db.query(PublicationDelivery).filter_by(
        recommendation_id=scene.rec.id, telegram_channel_id=ANALYST_CHAT,
        operation='FOLLOWER_NOTICE').all()
    assert sorted(row.status for row in notices) == ['FAILED', 'SENT', 'SENT']
    await fresh.process_due_once()
    assert len(_private_texts(scene)) == 2  # nothing more, ever


@pytest.mark.asyncio
async def test_five_edits_every_40s_no_edit_lost_in_longer_chain(scene):
    fresh = await _edit_deposits_fail(scene, offsets=[0, 40, 80, 120, 160])
    texts = _private_texts(scene)
    # Grouping anchors on the surviving notice's occurrence: pairs
    # inside the 60-second window, the first edit separate — and
    # every one of the five fields delivered exactly once.
    _assert_groups(texts, [(0,), (1, 2), (3, 4)])
    notices = scene.db.query(PublicationDelivery).filter_by(
        recommendation_id=scene.rec.id, telegram_channel_id=ANALYST_CHAT,
        operation='FOLLOWER_NOTICE').all()
    assert sorted(row.status for row in notices) == [
        'FAILED', 'FAILED', 'SENT', 'SENT', 'SENT']
    await fresh.process_due_once()
    assert len(_private_texts(scene)) == 3


@pytest.mark.parametrize('newer_state', ['attempted_unconfirmed', 'sent'])
def test_older_edit_separate_when_newer_edit_cannot_accept_merge(scene, newer_state):
    """The only newer edit inside the window cannot take the older
    edit's content (an unconfirmed attempt is never rewritten; a sent
    notice is already standing). The older edit must still send on
    its own instead of being dropped bare."""
    base = datetime.now(timezone.utc) - timedelta(minutes=10)
    newer = scene.outbox.enqueue_private_notice(
        scene.db, recipient_chat_id=ANALYST_CHAT,
        text='✏️ #BTCUSDT LONG — عُدّلت الأهداف من 110,000/120,000 إلى 115,000/120,000',
        event_key='edit7:targets', recommendation_id=scene.rec.id,
        payload={'supersede_scope': f'analyst-edit:{scene.rec.id}',
                 'notice_kind': 'analyst_edit', 'notice_event_seq': 200,
                 'notice_event_at': (base + timedelta(seconds=40)).isoformat(),
                 'edits': [{'field': 'targets', 'label': 'عُدّلت الأهداف',
                            'before': '110,000/120,000', 'after': '115,000/120,000'}]})
    if newer_state == 'attempted_unconfirmed':
        newer.attempts = 1
    else:
        newer.status = 'SENT'
        newer.attempts = 1
    scene.db.commit()
    older = scene.outbox.enqueue_private_notice(
        scene.db, recipient_chat_id=ANALYST_CHAT,
        text='✏️ #BTCUSDT LONG — عُدّل وقف الخسارة من 95,000 إلى 96,000',
        event_key='edit7:stop', recommendation_id=scene.rec.id,
        payload={'supersede_scope': f'analyst-edit:{scene.rec.id}',
                 'notice_kind': 'analyst_edit', 'notice_event_seq': 100,
                 'notice_event_at': base.isoformat(),
                 'edits': [{'field': 'stop_loss', 'label': 'عُدّل وقف الخسارة',
                            'before': '95,000', 'after': '96,000'}]})
    scene.db.commit()
    scene.db.expire_all()
    older = scene.db.get(PublicationDelivery, older.id)
    newer = scene.db.get(PublicationDelivery, newer.id)
    assert older.status == 'PENDING'
    assert 'وقف الخسارة' in older.payload_json['text']
    assert 'الأهداف' not in older.payload_json['text']
    assert 'وقف الخسارة' not in newer.payload_json['text']
