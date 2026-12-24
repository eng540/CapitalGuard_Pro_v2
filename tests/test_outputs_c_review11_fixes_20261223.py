"""Reviewer HOLD (eleventh review) fixes for outputs-C at 96b8b8a8.

1) Edit-group order was judged by delivery row id. When the
   0-second private deposit failed and was recovered after the
   40/80 edits had saved, regrouping put the (0,40) group on the
   fresh recovered row — a larger id than the (80) group's row —
   so the sweep sent (80) first. Occurrence, never the row a
   group happens to sit on, orders edit groups: (0,40) sends
   before (80) even when their row ids are inverted. The channel
   guard/batch share the rule, and so does everything the inversion
   generated there: enqueue-time supersede beside a lifecycle
   notice, and predecessor deletion for the one standing post.

2) The due fetch stopped at the first 100 rows. When all 100
   were edit groups waiting on a deferred earlier group, the
   batch came back empty although an independent notice was due
   just outside the fetch: it waited sweep after sweep behind
   rows that could not send. Selection must look past waiting
   rows until the batch fills or due work is exhausted, without
   advancing the deferral it waits on.
"""
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services.publication_outbox_service import (
    PublicationOutboxService)
from capitalguard.domain.ports import TelegramRetryAfter
from capitalguard.infrastructure.db.models import PublicationDelivery
from tests.test_outputs_c_review_fixes_20261223 import (
    ANALYST_CHAT, CHANNEL, _publish, scene)  # noqa: F401
from tests.test_outputs_c_review7_fixes_20261223 import _EDITS, _private_texts
from tests.test_outputs_c_review8_fixes_20261223 import (
    _private_rows, _stage_edits)


@pytest.mark.asyncio
async def test_private_recovered_group_sends_before_later_group_despite_row_ids(scene):
    # The 0-second private deposit fails; 40/80 save and group.
    # Recovery regroups to (0,40)/(80), with (0,40) on the fresh
    # recovered row — the larger row id.
    await _stage_edits(scene, offsets=[0, 40, 80], fail_first_private=True)
    fresh = PublicationOutboxService(scene.repo, scene.notifier)
    await fresh.process_due_once()
    scene.db.expire_all()
    texts = _private_texts(scene)
    assert len(texts) == 2, texts
    # Strict send order: the (0,40) notice first, then (80).
    assert _EDITS[0][1] in texts[0] and _EDITS[1][1] in texts[0], texts
    assert _EDITS[2][1] not in texts[0], texts
    assert _EDITS[2][1] in texts[1], texts
    assert _EDITS[0][1] not in texts[1] and _EDITS[1][1] not in texts[1], texts
    sent = [row for row in _private_rows(scene) if row.status == 'SENT']
    assert len(sent) == 2
    first_group = next(row for row in sent
                       if _EDITS[0][1] in row.payload_json['text'])
    later_group = next(row for row in sent
                       if _EDITS[2][1] in row.payload_json['text'])
    # The scenario really is inverted row ids, sent in occurrence
    # order anyway; nothing repeats on a further sweep.
    assert first_group.id > later_group.id
    await fresh.process_due_once()
    assert len(_private_texts(scene)) == 2


@pytest.mark.asyncio
async def test_channel_earlier_edit_on_larger_row_sends_first(scene):
    # Channel shares the guard/batch: edits at 40/80 save and group
    # first, the 0-second edit arrives after them on a larger row
    # as its own group. It occurred first, so it sends first.
    await _publish(scene)
    base = datetime.now(timezone.utc) - timedelta(minutes=10)
    for index, offset in ((1, 40), (2, 80), (0, 0)):
        field, label, before, after = _EDITS[index]
        scene.outbox.enqueue_operation(
            scene.db, scene.rec.id, [CHANNEL], 'REPLY',
            f'edit11:channel:{index}',
            payload={'text': f'✏️ #BTCUSDT LONG — {label} من {before} إلى {after}',
                     'notice_kind': 'analyst_edit',
                     'notice_event_at': (base + timedelta(
                         seconds=offset)).isoformat(),
                     'edits': [{'field': field, 'label': label,
                                'before': before, 'after': after}]})
    scene.db.commit()
    scene.db.expire_all()
    pending = scene.db.query(PublicationDelivery).filter_by(
        recommendation_id=scene.rec.id, telegram_channel_id=CHANNEL,
        operation='REPLY', status='PENDING').all()
    assert len(pending) == 2
    earlier = next(row for row in pending
                   if _EDITS[0][1] in row.payload_json['text'])
    later = next(row for row in pending
                 if _EDITS[2][1] in row.payload_json['text'])
    assert earlier.id > later.id  # inverted row ids, by construction
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    texts = [call.args[2] for call in
             scene.notifier.post_notification_reply.await_args_list]
    assert len(texts) == 2, texts
    assert _EDITS[0][1] in texts[0] and _EDITS[2][1] not in texts[0], texts
    assert _EDITS[2][1] in texts[1], texts
    await scene.outbox.process_due_once()
    assert len(scene.notifier.post_notification_reply.await_args_list) == 2


def _edit_payload(index, base):
    return {'text': f'✏️ #BTCUSDT LONG — تعديل {index} من {index} إلى {index + 1}',
            'notice_kind': 'analyst_edit',
            'notice_event_at': (base + timedelta(seconds=120 * index)).isoformat(),
            'edits': [{'field': f'field_{index}', 'label': f'تعديل {index}',
                       'before': str(index), 'after': str(index + 1)}]}


@pytest.mark.asyncio
async def test_full_fetch_of_waiting_groups_does_not_hide_independent_notice(scene):
    await _publish(scene)
    # Drain the D publish receipt first: it is a separate private
    # notice and must not consume the flaky first contact below.
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    base = datetime.now(timezone.utc) - timedelta(hours=4)

    def enqueue_private(index):
        payload = _edit_payload(index, base)
        scene.outbox.enqueue_private_notice(
            scene.db, recipient_chat_id=ANALYST_CHAT,
            text=payload.pop('text'), event_key=f'edit11:private:{index}',
            recommendation_id=scene.rec.id,
            payload={'supersede_scope': f'analyst-edit:{scene.rec.id}',
                     'notice_event_seq': 100 * (index + 1), **payload})

    # The older group meets a 429 and is deferred an hour.
    contacts = []

    async def flaky(*args, **kwargs):
        contacts.append(args)
        if len(contacts) == 1:
            raise TelegramRetryAfter(3600)
        return (args[0], 900 + len(contacts))

    scene.notifier.send_private_text = AsyncMock(side_effect=flaky)
    enqueue_private(0)
    scene.db.commit()
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    deferred = _private_rows(scene)[0]
    assert deferred.status == 'RETRY'
    deferred_until = deferred.next_attempt_at.replace(tzinfo=timezone.utc)
    assert deferred_until > datetime.now(timezone.utc) + timedelta(minutes=30)
    # 100 later groups, all due before the independent notice
    # below and all waiting on the deferred group: they fill the
    # whole first fetch window (max(limit * 4, 100) = 100).
    for index in range(1, 101):
        enqueue_private(index)
    # One independent notice, due now, behind all 100 in fetch order.
    independent_chat = ANALYST_CHAT + 1
    scene.outbox.enqueue_private_notice(
        scene.db, recipient_chat_id=independent_chat,
        text='✅ #BTCUSDT LONG — تحقّق الهدف 1 عند 110,000',
        event_key='edit11:independent', recommendation_id=scene.rec.id,
        payload={'notice_kind': 'target'})
    scene.db.commit()
    scene.db.expire_all()
    waiting = [row for row in _private_rows(scene) if row.status == 'PENDING']
    assert len(waiting) == 100
    # One sweep: the independent notice sends now; no waiting group
    # overtakes the deferred one and the deferral is not advanced.
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    independent = scene.db.query(PublicationDelivery).filter_by(
        telegram_channel_id=independent_chat,
        operation='FOLLOWER_NOTICE').one()
    assert independent.status == 'SENT', (
        independent.status, independent.last_error)
    assert [args[1] for args in contacts[1:]] == [
        '✅ #BTCUSDT LONG — تحقّق الهدف 1 عند 110,000']
    rows = _private_rows(scene)
    assert sorted(row.status for row in rows) == ['PENDING'] * 100 + ['RETRY']
    deferred = next(row for row in rows if row.status == 'RETRY')
    assert deferred.next_attempt_at.replace(
        tzinfo=timezone.utc) == deferred_until
    # The deferral expires: every group sends exactly once, in
    # occurrence order, and a further sweep repeats nothing.
    deferred.next_attempt_at = datetime.now(timezone.utc)
    scene.db.commit()
    for _ in range(6):
        await scene.outbox.process_due_once()
        scene.db.expire_all()
        if all(row.status == 'SENT' for row in _private_rows(scene)):
            break
    assert [row.status for row in _private_rows(scene)] == ['SENT'] * 101, [
        (row.status, row.last_error) for row in _private_rows(scene)]
    sent_indexes = [int(re.search(r'تعديل (\d+) من', args[1]).group(1))
                    for args in contacts[2:]]
    assert sent_indexes == list(range(101))
    await scene.outbox.process_due_once()
    assert len(contacts) == 103  # 429 + independent + 101 groups


def _channel_rows(scene):
    return scene.db.query(PublicationDelivery).filter_by(
        recommendation_id=scene.rec.id, telegram_channel_id=CHANNEL,
        operation='REPLY').order_by(PublicationDelivery.id).all()


def _channel_texts(scene):
    return [call.args[2] for call in
            scene.notifier.post_notification_reply.await_args_list]


@pytest.mark.asyncio
async def test_channel_earlier_edit_saved_after_later_lifecycle_is_stale(scene):
    # Same inversion beside a lifecycle notice: the target notice
    # (80s) saves first on the smaller row, the earlier edit (0s)
    # after it. Row-id supersede dropped the target notice and sent
    # the stale edit; occurrence makes the edit stale beside the
    # later event, as the private scope already judged it.
    await _publish(scene)
    base = datetime.now(timezone.utc) - timedelta(minutes=10)
    scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], 'REPLY', 'edit11:lifecycle',
        payload={'text': '🎯 #BTCUSDT LONG — تحقّق الهدف 1',
                 'notice_event_at': (base + timedelta(seconds=80)).isoformat()})
    field, label, before, after = _EDITS[0]
    scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], 'REPLY', 'edit11:stale-edit',
        payload={'text': f'✏️ #BTCUSDT LONG — {label} من {before} إلى {after}',
                 'notice_kind': 'analyst_edit',
                 'notice_event_at': base.isoformat(),
                 'edits': [{'field': field, 'label': label,
                            'before': before, 'after': after}]})
    scene.db.commit()
    scene.db.expire_all()
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    texts = _channel_texts(scene)
    assert len(texts) == 1 and 'الهدف' in texts[0], texts
    rows = _channel_rows(scene)
    assert [(row.status, row.last_error) for row in rows] == [
        ('SENT', None), ('FAILED', 'SUPERSEDED_BY_NEWER_EVENT')]
    await scene.outbox.process_due_once()
    assert len(_channel_texts(scene)) == 1


@pytest.mark.asyncio
async def test_channel_earlier_lifecycle_saved_after_later_one_yields(scene):
    # The later lifecycle notice saves first; the earlier one saved
    # after it must yield to it, not drop it as superseded and send
    # in its place.
    await _publish(scene)
    base = datetime.now(timezone.utc) - timedelta(minutes=10)
    for index, offset in ((2, 80), (1, 40)):
        scene.outbox.enqueue_operation(
            scene.db, scene.rec.id, [CHANNEL], 'REPLY',
            f'edit11:lifecycle:{index}',
            payload={'text': f'🎯 #BTCUSDT LONG — تحقّق الهدف {index}',
                     'notice_event_at': (base + timedelta(
                         seconds=offset)).isoformat()})
    scene.db.commit()
    scene.db.expire_all()
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    texts = _channel_texts(scene)
    assert len(texts) == 1 and 'الهدف 2' in texts[0], texts
    assert [(row.status, row.last_error) for row in _channel_rows(scene)] == [
        ('SENT', None), ('FAILED', 'SUPERSEDED_BY_NEWER_EVENT')]


@pytest.mark.asyncio
async def test_channel_later_group_deletes_earlier_post_despite_row_ids(scene):
    # One live notice stands: when the (80) group sends after the
    # earlier group on the larger row, it deletes that group's
    # post. Row-id predecessor resolution saw no predecessor and
    # left both posts standing.
    await _publish(scene)
    base = datetime.now(timezone.utc) - timedelta(minutes=10)
    for index, offset in ((2, 80), (0, 0)):
        field, label, before, after = _EDITS[index]
        scene.outbox.enqueue_operation(
            scene.db, scene.rec.id, [CHANNEL], 'REPLY',
            f'edit11:delete:{index}',
            payload={'text': f'✏️ #BTCUSDT LONG — {label} من {before} إلى {after}',
                     'notice_kind': 'analyst_edit',
                     'notice_event_at': (base + timedelta(
                         seconds=offset)).isoformat(),
                     'edits': [{'field': field, 'label': label,
                                'before': before, 'after': after}]})
    scene.db.commit()
    scene.db.expire_all()
    await scene.outbox.process_due_once()
    scene.db.expire_all()
    texts = _channel_texts(scene)
    assert len(texts) == 2, texts
    assert _EDITS[0][1] in texts[0] and _EDITS[2][1] in texts[1], texts
    earlier = next(row for row in _channel_rows(scene)
                   if _EDITS[0][1] in row.payload_json['text'])
    later = next(row for row in _channel_rows(scene)
                 if _EDITS[2][1] in row.payload_json['text'])
    assert earlier.id > later.id  # inverted row ids, by construction
    scene.notifier.delete_channel_message.assert_awaited_once_with(
        CHANNEL, earlier.payload_json['telegram_reply_message_id'])
