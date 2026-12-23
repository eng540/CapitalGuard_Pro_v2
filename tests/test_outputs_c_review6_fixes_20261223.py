"""Reviewer HOLD (sixth review) fixes for outputs-C at 3e1d91cb.

1) A legacy activation row for the same trade with neither the
   ``user_trade_id`` column nor a ``notice_event_seq`` stamp must not be
   judged newer than the final-target event: after recovery the final
   target notice is the only private message sent. A genuinely newer
   legacy row (saved after the recovered event) still blocks the older
   recovered notice.

2) Analyst stop/target edits merge only inside the 60-second grouping
   window judged by when the edits occurred, not by when recovery
   happens to enqueue them: inside the window one grouped message,
   outside it two separate messages in event order.
"""
from datetime import datetime, timedelta, timezone

import pytest

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.infrastructure.db.models import (
    PublicationDelivery, RecommendationEvent, UserTradeEvent)
from tests.test_outputs_c_review_fixes_20261223 import (
    ANALYST_CHAT, _personal_trade, _publish, scene)  # noqa: F401


def _private_texts(scene):
    return [call.args[1] for call in scene.notifier.send_private_text.await_args_list]


def _legacy_trade_notice(scene, trade, *, text, key, created_at):
    """Saved before both stamps: scope only in the payload, the
    user_trade_id column NULL and no notice_event_seq at all."""
    row = PublicationDelivery(
        recommendation_id=scene.rec.id, user_trade_id=None,
        telegram_channel_id=ANALYST_CHAT, operation='FOLLOWER_NOTICE',
        status='PENDING', idempotency_key=key,
        payload_json={'text': text, 'supersede_scope': f'trade:{trade.id}'},
        next_attempt_at=created_at, created_at=created_at,
        updated_at=created_at)
    scene.db.add(row)
    scene.db.commit()
    assert row.user_trade_id is None
    assert 'notice_event_seq' not in row.payload_json
    return row


def _store_intent(scene, trade, *, title, detail, event_type, event_at,
                  tamper_watermark=None):
    life = LifecycleService(repo=scene.repo, notifier=scene.notifier,
                            outbox_service=scene.outbox)
    event = UserTradeEvent(user_trade_id=trade.id, event_type=event_type,
                           event_data={}, event_timestamp=event_at)
    scene.db.add(event)
    scene.db.flush()
    assert life._store_notice_intent(
        scene.db, trade, title, detail, 'AUTO', None, event,
        notice_event_seq=event.id)
    scene.db.commit()
    intent_row = scene.db.query(UserTradeEvent).filter_by(
        user_trade_id=trade.id, event_type='PRIVATE_NOTICE_INTENT').one()
    if tamper_watermark is not None:
        # An intent stored before the watermark learned to see legacy
        # scope-only rows: its watermark never counted that row.
        intent = dict(intent_row.event_data['private_notice_intent'])
        intent['notice_event_watermark'] = tamper_watermark
        intent_row.event_data = {'private_notice_intent': intent}
        scene.db.commit()
    return intent_row


@pytest.mark.asyncio
async def test_legacy_activation_without_column_or_seq_final_target_alone_after_recovery(scene):
    await _publish(scene)
    trade = _personal_trade(scene)
    now = datetime.now(timezone.utc)
    legacy = _legacy_trade_notice(
        scene, trade, key='legacy6:activation',
        text='▶️ تفعّلت الصفقة\nالأصل: BTCUSDT',
        created_at=now - timedelta(seconds=120))
    # The watermark taken at the final-target event must count the
    # legacy scope-only row that already existed then.
    assert LifecycleService._notice_watermark(
        scene.db, ANALYST_CHAT, scene.rec.id, trade.id) >= legacy.id
    intent_row = _store_intent(
        scene, trade, title='🏁 تحقّق الهدف الأخير',
        detail='الأصل: BTCUSDT · الهدف 120,000', event_type='TP_HIT',
        event_at=now - timedelta(seconds=60), tamper_watermark=0)

    fresh = PublicationOutboxService(scene.repo, scene.notifier)
    await fresh.process_due_once()
    scene.db.expire_all()
    texts = _private_texts(scene)
    assert len(texts) == 1
    assert 'الهدف الأخير' in texts[0]
    legacy = scene.db.get(PublicationDelivery, legacy.id)
    assert legacy.status == 'FAILED'
    final = scene.db.query(PublicationDelivery).filter_by(
        user_trade_id=trade.id, operation='FOLLOWER_NOTICE').one()
    assert final.status == 'SENT'
    assert legacy.payload_json.get('superseded_by') == final.id
    intent = scene.db.get(UserTradeEvent, intent_row.id).event_data[
        'private_notice_intent']
    assert intent['state'] == 'enqueued'
    await fresh.process_due_once()
    assert len(_private_texts(scene)) == 1  # nothing more, ever


@pytest.mark.asyncio
async def test_legacy_final_without_column_or_seq_still_blocks_older_activation(scene):
    await _publish(scene)
    trade = _personal_trade(scene)
    now = datetime.now(timezone.utc)
    _store_intent(
        scene, trade, title='▶️ تفعّلت الصفقة', detail='الأصل: BTCUSDT',
        event_type='ACTIVATED', event_at=now - timedelta(seconds=120),
        tamper_watermark=0)
    # Genuinely newer: saved after the activation event, still with
    # neither the column nor the sequence stamp.
    legacy = _legacy_trade_notice(
        scene, trade, key='legacy6:final',
        text='🏁 تحقّق الهدف الأخير\nالأصل: BTCUSDT',
        created_at=now - timedelta(seconds=60))

    fresh = PublicationOutboxService(scene.repo, scene.notifier)
    await fresh.process_due_once()
    scene.db.expire_all()
    texts = _private_texts(scene)
    assert len(texts) == 1
    assert 'الهدف الأخير' in texts[0]
    assert scene.db.get(PublicationDelivery, legacy.id).status == 'SENT'
    activation = scene.db.query(PublicationDelivery).filter_by(
        user_trade_id=trade.id, operation='FOLLOWER_NOTICE').one()
    assert activation.status == 'FAILED'
    assert activation.payload_json.get('superseded_by') == legacy.id


async def _both_edit_deposits_fail(scene, *, gap_seconds):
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
    scene.db.add(RecommendationEvent(
        recommendation_id=scene.rec.id, event_type='SL_UPDATED',
        event_data={'old': '95000', 'new': '96000'}, event_timestamp=base))
    scene.db.flush()
    await life.notify_reply(
        scene.rec.id,
        '✏️ #BTCUSDT LONG — عُدّل وقف الخسارة من 95,000 إلى 96,000', scene.db,
        notice_kind='analyst_edit',
        edits=[{'field': 'stop_loss', 'label': 'عُدّل وقف الخسارة',
                'before': '95,000', 'after': '96,000'}])
    scene.db.add(RecommendationEvent(
        recommendation_id=scene.rec.id, event_type='TP_UPDATED',
        event_data={'targets': ['115000', '120000']},
        event_timestamp=base + timedelta(seconds=gap_seconds)))
    scene.db.flush()
    await life.notify_reply(
        scene.rec.id,
        '✏️ #BTCUSDT LONG — عُدّلت الأهداف من 110,000/120,000 إلى 115,000/120,000',
        scene.db,
        notice_kind='analyst_edit',
        edits=[{'field': 'targets', 'label': 'عُدّلت الأهداف',
                'before': '110,000/120,000', 'after': '115,000/120,000'}])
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


@pytest.mark.asyncio
async def test_stop_and_target_edits_inside_60s_merge_after_recovery(scene):
    fresh = await _both_edit_deposits_fail(scene, gap_seconds=30)
    texts = _private_texts(scene)
    assert len(texts) == 1
    assert 'وقف الخسارة' in texts[0] and '95,000' in texts[0] and '96,000' in texts[0]
    assert 'الأهداف' in texts[0] and '115,000' in texts[0]
    notices = scene.db.query(PublicationDelivery).filter_by(
        recommendation_id=scene.rec.id, telegram_channel_id=ANALYST_CHAT,
        operation='FOLLOWER_NOTICE').all()
    assert sorted(row.status for row in notices) == ['FAILED', 'SENT']
    await fresh.process_due_once()
    assert len(_private_texts(scene)) == 1


@pytest.mark.asyncio
async def test_stop_and_target_edits_outside_60s_stay_separate_after_recovery(scene):
    fresh = await _both_edit_deposits_fail(scene, gap_seconds=120)
    texts = _private_texts(scene)
    assert len(texts) == 2
    # Event order: the stop edit first, carrying no targets content,
    # then the targets edit carrying no stop content.
    assert 'وقف الخسارة' in texts[0] and 'الأهداف' not in texts[0]
    assert 'الأهداف' in texts[1] and 'وقف الخسارة' not in texts[1]
    notices = scene.db.query(PublicationDelivery).filter_by(
        recommendation_id=scene.rec.id, telegram_channel_id=ANALYST_CHAT,
        operation='FOLLOWER_NOTICE').all()
    assert [row.status for row in notices] == ['SENT', 'SENT']
    await fresh.process_due_once()
    assert len(_private_texts(scene)) == 2


def test_saved_edit_outside_60s_not_merged_or_superseded_by_newer_edit(scene):
    base = datetime.now(timezone.utc) - timedelta(minutes=10)
    older = scene.outbox.enqueue_private_notice(
        scene.db, recipient_chat_id=ANALYST_CHAT,
        text='✏️ #BTCUSDT LONG — عُدّل وقف الخسارة من 95,000 إلى 96,000',
        event_key='edit:stop', recommendation_id=scene.rec.id,
        payload={'supersede_scope': f'analyst-edit:{scene.rec.id}',
                 'notice_kind': 'analyst_edit', 'notice_event_seq': 100,
                 'notice_event_at': base.isoformat(),
                 'edits': [{'field': 'stop_loss', 'label': 'عُدّل وقف الخسارة',
                            'before': '95,000', 'after': '96,000'}]})
    newer = scene.outbox.enqueue_private_notice(
        scene.db, recipient_chat_id=ANALYST_CHAT,
        text='✏️ #BTCUSDT LONG — عُدّلت الأهداف من 110,000/120,000 إلى 115,000/120,000',
        event_key='edit:targets', recommendation_id=scene.rec.id,
        payload={'supersede_scope': f'analyst-edit:{scene.rec.id}',
                 'notice_kind': 'analyst_edit', 'notice_event_seq': 200,
                 'notice_event_at': (base + timedelta(seconds=120)).isoformat(),
                 'edits': [{'field': 'targets', 'label': 'عُدّلت الأهداف',
                            'before': '110,000/120,000', 'after': '115,000/120,000'}]})
    scene.db.commit()
    scene.db.expire_all()
    older = scene.db.get(PublicationDelivery, older.id)
    newer = scene.db.get(PublicationDelivery, newer.id)
    assert older.status == 'PENDING' and newer.status == 'PENDING'
    assert 'الأهداف' not in older.payload_json['text']
    assert 'وقف الخسارة' not in newer.payload_json['text']
