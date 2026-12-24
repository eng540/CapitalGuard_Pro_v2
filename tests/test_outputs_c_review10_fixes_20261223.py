"""Reviewer HOLD (tenth review) fix for outputs-C at 2a394792.

The edit-group deferral itself held, but a full due batch starved
it: 25 later edit groups, all waiting on an older deferred group,
filled every batch slot. The sweep skipped each of them for
waiting, yet never selected the older group outside the batch —
the later groups have earlier due times, so they won every
following batch too, and sending stayed stuck even after the
429 deferral expired.

Batch selection must not let sequence-blocked rows consume the
slots their blocker needs: after the deferral expires the older
group publishes first, then the later groups, in order, with
nothing dropped or repeated. Channel and private edit groups
share the selection, so both are proven.
"""
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from capitalguard.domain.ports import TelegramRetryAfter
from capitalguard.infrastructure.db.models import PublicationDelivery
from tests.test_outputs_c_review_fixes_20261223 import (
    ANALYST_CHAT, CHANNEL, _publish, scene)  # noqa: F401

GROUPS = 26  # one older group plus a full batch of 25 later groups


def _text(index):
    return f'✏️ #BTCUSDT LONG — تعديل {index} من {index} إلى {index + 1}'


def _payload(index, base):
    return {'text': _text(index), 'notice_kind': 'analyst_edit',
            'notice_event_at': (base + timedelta(seconds=120 * index)).isoformat(),
            'edits': [{'field': f'field_{index}', 'label': f'تعديل {index}',
                       'before': str(index), 'after': str(index + 1)}]}


def _sent_indexes(texts):
    return [int(re.search(r'تعديل (\d+) من', text).group(1))
            for text in texts]


def _fail_first_with_retry_after(scene, attr):
    contacts = []
    counter = {'id': 900}

    async def flaky(*args, **kwargs):
        contacts.append(args)
        if len(contacts) == 1:
            raise TelegramRetryAfter(3600)
        counter['id'] += 1
        if attr == 'send_private_text':
            return (args[0], counter['id'])
        return counter['id']

    setattr(scene.notifier, attr, AsyncMock(side_effect=flaky))
    return contacts


async def _run_full_batch_scenario(scene, *, enqueue, rows, sent_texts, flaky_attr):
    await _publish(scene)
    # Drain the D publish receipt before the flaky contact is
    # installed: it is a separate private notice and must not
    # consume the 429 meant for the older edit group.
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    _fail_first_with_retry_after(scene, flaky_attr)
    base = datetime.now(timezone.utc) - timedelta(hours=2)
    enqueue(0, base)
    scene.db.commit()
    # The older group meets a 429 and is deferred an hour.
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    deferred = rows()[0]
    assert deferred.status == 'RETRY'
    assert deferred.last_error == 'TELEGRAM_RETRY_AFTER'
    # A full batch of later groups becomes due while it waits.
    for index in range(1, GROUPS):
        enqueue(index, base)
    scene.db.commit()
    scene.db.expire_all()
    assert len([row for row in rows() if row.status == 'PENDING']) == 25
    # Sweeps before the deferral expires send nothing and drop
    # nothing: every later group waits for the older one.
    await scene.outbox.process_due_once()
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    assert sent_texts() == []
    assert sorted(row.status for row in rows()) == (
        ['PENDING'] * 25 + ['RETRY'])
    # The deferral expires. The older group must now be selected
    # ahead of the full batch of later groups (whose due times are
    # earlier), then the later groups follow in occurrence order.
    deferred.next_attempt_at = datetime.now(timezone.utc)
    scene.db.commit()
    for _ in range(4):
        await scene.outbox.process_due_once()
        scene.db.expire_all()
        if all(row.status == 'SENT' for row in rows()):
            break
    assert [row.status for row in rows()] == ['SENT'] * GROUPS, [
        (row.status, row.last_error) for row in rows()]
    assert _sent_indexes(sent_texts()) == list(range(GROUPS))
    # Nothing repeats on a further sweep.
    await scene.outbox.process_due_once()
    assert _sent_indexes(sent_texts()) == list(range(GROUPS))


@pytest.mark.asyncio
async def test_channel_full_batch_of_waiting_groups_does_not_starve_older(scene):

    def enqueue(index, base):
        scene.outbox.enqueue_operation(
            scene.db, scene.rec.id, [CHANNEL], 'REPLY',
            f'edit10:channel:{index}', payload=_payload(index, base))

    def rows():
        return scene.db.query(PublicationDelivery).filter_by(
            recommendation_id=scene.rec.id, telegram_channel_id=CHANNEL,
            operation='REPLY').order_by(PublicationDelivery.id).all()

    def sent_texts():
        # First contact was the 429; the rest are real sends.
        return [call.args[2] for call in
                scene.notifier.post_notification_reply.await_args_list[1:]]

    await _run_full_batch_scenario(
        scene, enqueue=enqueue, rows=rows, sent_texts=sent_texts,
        flaky_attr='post_notification_reply')


@pytest.mark.asyncio
async def test_private_full_batch_of_waiting_groups_does_not_starve_older(scene):

    def enqueue(index, base):
        payload = _payload(index, base)
        scene.outbox.enqueue_private_notice(
            scene.db, recipient_chat_id=ANALYST_CHAT,
            text=payload.pop('text'), event_key=f'edit10:private:{index}',
            recommendation_id=scene.rec.id,
            payload={'supersede_scope': f'analyst-edit:{scene.rec.id}',
                     'notice_event_seq': 100 * (index + 1), **payload})

    def rows():
        return [row for row in scene.db.query(PublicationDelivery).filter_by(
            recommendation_id=scene.rec.id, telegram_channel_id=ANALYST_CHAT,
            operation='FOLLOWER_NOTICE').order_by(
                PublicationDelivery.id).all()
            if (row.payload_json or {}).get('notice_kind') != 'publish_receipt']

    def sent_texts():
        return [call.args[1] for call in
                scene.notifier.send_private_text.await_args_list[1:]]

    await _run_full_batch_scenario(
        scene, enqueue=enqueue, rows=rows, sent_texts=sent_texts,
        flaky_attr='send_private_text')
