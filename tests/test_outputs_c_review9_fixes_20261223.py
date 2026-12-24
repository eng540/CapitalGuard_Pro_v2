"""Reviewer HOLD (ninth review) fixes for outputs-C at 990d47c3.

The anchored partition (0,40)/(80) held normally, but a 429 deferral
broke it twice:

1) Channel: when the first edit group was deferred past the second
   group's due time, the delivery worker dropped the first group as
   superseded by the second, although the groups are independent.
2) Private: when the (40,80) group was deferred and the 0-second
   edit was then recovered, regrouping moved the 40-second edit into
   a fresh (0,40) row that was due at once, bypassing the deferral.

A deferral now follows the edit content it covers: no regrouping or
merge makes a covered edit sendable before the deferral expires,
and an independent edit group is never dropped or overtaken by a
later edit group.
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services.publication_outbox_service import (
    PublicationOutboxService)
from capitalguard.domain.ports import TelegramRetryAfter
from capitalguard.infrastructure.db.models import PublicationDelivery
from tests.test_outputs_c_review_fixes_20261223 import (
    ANALYST_CHAT, CHANNEL, _entity, scene)  # noqa: F401
from tests.test_outputs_c_review7_fixes_20261223 import (
    _EDITS, _assert_groups, _private_texts)
from tests.test_outputs_c_review8_fixes_20261223 import (
    _private_rows, _stage_edits)


def _channel_rows(scene):
    return scene.db.query(PublicationDelivery).filter_by(
        recommendation_id=scene.rec.id, telegram_channel_id=CHANNEL,
        operation='REPLY').order_by(PublicationDelivery.id).all()


def _channel_texts(scene):
    return [call.args[2] for call in
            scene.notifier.post_notification_reply.await_args_list]


def _fail_first_with_retry_after(scene, attr, *, seconds=3600):
    """First contact on ``attr`` is a 429; later contacts succeed and
    are recorded on the returned list."""
    contacts = []
    counter = {'id': 900}

    async def flaky(*args, **kwargs):
        contacts.append(args)
        if len(contacts) == 1:
            raise TelegramRetryAfter(seconds)
        counter['id'] += 1
        if attr == 'send_private_text':
            return (args[0], counter['id'])
        return counter['id']

    setattr(scene.notifier, attr, AsyncMock(side_effect=flaky))
    return contacts


@pytest.mark.asyncio
async def test_channel_first_group_deferred_second_group_waits_both_send(scene):
    await _stage_edits(scene, offsets=[0, 40, 80])
    _fail_first_with_retry_after(scene, 'post_notification_reply')
    # One ordinary sweep: the (0,40) group meets the 429 and is
    # deferred an hour, past the (80) group's due time. The second
    # group must neither drop the first as superseded nor overtake
    # it, and the deferral must not be bypassed.
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    rows = _channel_rows(scene)
    assert sorted(row.status for row in rows) == [
        'FAILED', 'PENDING', 'RETRY'], [
            (row.status, row.last_error) for row in rows]
    deferred = next(row for row in rows if row.status == 'RETRY')
    waiting = next(row for row in rows if row.status == 'PENDING')
    assert deferred.last_error == 'TELEGRAM_RETRY_AFTER'
    assert _EDITS[0][1] in deferred.payload_json['text']
    assert _EDITS[2][1] in waiting.payload_json['text']
    assert len(_channel_texts(scene)) == 1  # only the 429 contact
    # Another sweep before the deferral expires changes nothing.
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    assert sorted(row.status for row in _channel_rows(scene)) == [
        'FAILED', 'PENDING', 'RETRY']
    assert len(_channel_texts(scene)) == 1
    # The deferral expires: both groups send, in occurrence order,
    # and nothing is lost or repeated.
    deferred.next_attempt_at = datetime.now(timezone.utc)
    scene.db.commit()
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    # The waiting group was evaluated before the deferred one in
    # that sweep and correctly waited; the next sweep sends it.
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    _assert_groups(_channel_texts(scene)[1:], [(0, 1), (2,)])
    assert sorted(row.status for row in _channel_rows(scene)) == [
        'FAILED', 'SENT', 'SENT']
    await scene.outbox.process_due_once()
    assert len(_channel_texts(scene)) == 3


@pytest.mark.asyncio
async def test_private_regroup_after_deferral_respects_due_and_loses_nothing(scene):
    # The 0-second private deposit fails (durable intent); 40/80 save
    # and group together, then that group meets a 429.
    base = await _stage_edits(scene, offsets=[0, 40, 80],
                              fail_first_private=True)
    pending = [row for row in _private_rows(scene) if row.status == 'PENDING']
    assert len(pending) == 1
    _fail_first_with_retry_after(scene, 'send_private_text')
    result = await scene.outbox._deliver_one(pending[0].id, _entity(scene))
    assert result['bucket'] == 'retry'
    scene.db.expire_all()
    deferred_until = pending[0].next_attempt_at.replace(
        tzinfo=timezone.utc)
    assert deferred_until > datetime.now(timezone.utc) + timedelta(minutes=30)
    # A fresh worker recovers the 0-second edit and regroups to
    # (0,40)/(80). Every regrouped notice carries an edit the 429
    # already covered, so none may become due before the deferral
    # expires — in particular the 40-second edit must not ride the
    # fresh recovered row out early.
    fresh = PublicationOutboxService(scene.repo, scene.notifier)
    await fresh.process_due_once()
    scene.db.expire_all()
    rows = _private_rows(scene)
    live = [row for row in rows if row.status in ('PENDING', 'RETRY')]
    assert len(live) == 2, [(row.status, row.last_error) for row in rows]
    _assert_groups([row.payload_json['text'] for row in live],
                   [(0, 1), (2,)])
    for row in live:
        assert row.next_attempt_at.replace(
            tzinfo=timezone.utc) >= deferred_until
    assert len(_private_texts(scene)) == 1  # only the 429 contact
    # The deferral expires: both groups send exactly once, in order.
    for row in live:
        row.next_attempt_at = datetime.now(timezone.utc)
    scene.db.commit()
    await fresh.process_due_once()
    scene.db.expire_all()
    _assert_groups(_private_texts(scene)[1:], [(0, 1), (2,)])
    assert sorted(row.status for row in _private_rows(scene)) == [
        'FAILED', 'SENT', 'SENT']
    await fresh.process_due_once()
    assert len(_private_texts(scene)) == 3


@pytest.mark.asyncio
async def test_channel_edit_merging_deferred_group_inherits_deferral(scene):
    """Same cause, channel merge path: an edit inside the anchored
    window arriving after the group was deferred merges the deferred
    content into its fresh row — that row must inherit the deferral
    instead of sending the covered edits at once."""
    base = await _stage_edits(scene, offsets=[0, 40])
    _fail_first_with_retry_after(scene, 'post_notification_reply')
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    deferred = next(row for row in _channel_rows(scene)
                    if row.status == 'RETRY')
    deferred_until = deferred.next_attempt_at.replace(
        tzinfo=timezone.utc)
    field, label, before, after = _EDITS[2]
    merged, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], 'REPLY', 'edit9:entry',
        payload={'text': f'✏️ #BTCUSDT LONG — {label} من {before} إلى {after}',
                 'notice_kind': 'analyst_edit',
                 'notice_event_at': (base + timedelta(seconds=50)).isoformat(),
                 'edits': [{'field': field, 'label': label,
                            'before': before, 'after': after}]})
    scene.db.commit()
    scene.db.expire_all()
    assert merged.status == 'PENDING'
    _assert_groups([merged.payload_json['text']], [(0, 1, 2)])
    assert merged.next_attempt_at.replace(
        tzinfo=timezone.utc) >= deferred_until
    contacts_before = len(_channel_texts(scene))
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    assert len(_channel_texts(scene)) == contacts_before  # no bypass
    assert merged.status == 'PENDING'
    merged.next_attempt_at = datetime.now(timezone.utc)
    scene.db.commit()
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    assert merged.status == 'SENT'
    _assert_groups(_channel_texts(scene)[-1:], [(0, 1, 2)])
