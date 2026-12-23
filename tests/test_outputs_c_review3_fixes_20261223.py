"""Reviewer HOLD (third review) fixes for outputs-C at 2bb76b8f:
a recovered old private-notice intent must never supersede (or be sent
as newer than) a later final-target notice already saved pending, and
an analyst private-notice staging failure must neither roll back the
channel notice staged beside it nor lose the private notice itself."""
from decimal import Decimal

import pytest

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.infrastructure.db.models import (
    PublicationDelivery, RecommendationEvent, UserTradeEvent)
from tests.test_outputs_c_review_fixes_20261223 import (
    ANALYST_CHAT, CHANNEL, _personal_trade, _publish, scene)  # noqa: F401


def _private_texts(scene):
    return [call.args[1] for call in scene.notifier.send_private_text.await_args_list]


@pytest.mark.asyncio
async def test_recovered_old_activation_intent_never_supersedes_final_target(scene):
    trade = _personal_trade(scene)
    life = LifecycleService(repo=scene.repo, notifier=scene.notifier,
                            outbox_service=scene.outbox)
    life.alert_service = None
    original = scene.outbox.enqueue_private_notice

    def boom(*args, **kwargs):
        raise RuntimeError('staging insert failed')

    scene.outbox.enqueue_private_notice = boom
    await life.activate_pending_user_trade_async(
        str(ANALYST_CHAT), trade.id, Decimal('100000'), scene.db)
    scene.outbox.enqueue_private_notice = original
    intent_row = scene.db.query(UserTradeEvent).filter_by(
        user_trade_id=trade.id, event_type='PRIVATE_NOTICE_INTENT').one()
    assert intent_row.event_data['private_notice_intent']['state'] == 'pending'

    # The final-target event happens later and its private notice is
    # saved pending, waiting for the worker.
    final = scene.outbox.enqueue_private_notice(
        scene.db, recipient_chat_id=ANALYST_CHAT,
        text='🏁 تحقّق الهدف الأخير\nالأصل: BTCUSDT',
        event_key='final-target', user_trade_id=trade.id,
        payload={'supersede_scope': f'trade:{trade.id}'})
    scene.db.commit()
    assert final.status == 'PENDING'

    # Worker restart: recovery of the old activation intent runs in the
    # same maintenance pass that collects due work.
    fresh = PublicationOutboxService(scene.repo, scene.notifier)
    await fresh.process_due_once()
    scene.db.expire_all()
    final = scene.db.get(PublicationDelivery, final.id)
    assert final.status == 'SENT'  # the final-target notice survived
    texts = _private_texts(scene)
    assert len(texts) == 1 and 'الهدف الأخير' in texts[0]
    assert not any('تفعّلت الصفقة' in text for text in texts)  # never sent as newest
    notices = scene.db.query(PublicationDelivery).filter_by(
        user_trade_id=trade.id, operation='FOLLOWER_NOTICE').all()
    recovered = [row for row in notices if row.id != final.id]
    assert len(recovered) == 1
    assert recovered[0].status == 'FAILED'
    assert recovered[0].payload_json.get('superseded_by') == final.id
    intent = scene.db.get(UserTradeEvent, intent_row.id).event_data['private_notice_intent']
    assert intent['state'] == 'superseded'
    await fresh.process_due_once()
    assert len(_private_texts(scene)) == 1  # nothing more, ever


@pytest.mark.asyncio
async def test_analyst_private_staging_failure_keeps_channel_and_private(scene):
    await _publish(scene)
    life = LifecycleService(repo=scene.repo, notifier=scene.notifier,
                            outbox_service=scene.outbox)
    life.alert_service = None
    scene.db.add(RecommendationEvent(
        recommendation_id=scene.rec.id, event_type='TP2_HIT',
        event_data={'price': '120000'}))
    scene.db.flush()
    original = scene.outbox.enqueue_operation

    def boom(session, recommendation_id, channel_ids, operation, event_key,
             payload=None, **kwargs):
        if operation == 'FOLLOWER_NOTICE':
            raise RuntimeError('analyst private insert failed')
        return original(session, recommendation_id, channel_ids, operation,
                        event_key, payload=payload, **kwargs)

    scene.outbox.enqueue_operation = boom
    await life.notify_reply(
        scene.rec.id, '🏁 BTCUSDT — تحقّق الهدف الأخير', scene.db, operation='REPLY')
    scene.outbox.enqueue_operation = original
    scene.db.expire_all()
    # The channel notice staged beside the failing private insert was
    # not rolled back with it, and the private notice left a durable
    # intent in the same committed transaction.
    channel_rows = scene.db.query(PublicationDelivery).filter_by(
        recommendation_id=scene.rec.id, telegram_channel_id=CHANNEL,
        operation='REPLY').all()
    assert len(channel_rows) == 1 and channel_rows[0].status == 'PENDING'
    assert scene.db.query(PublicationDelivery).filter_by(
        recommendation_id=scene.rec.id, telegram_channel_id=ANALYST_CHAT,
        operation='FOLLOWER_NOTICE').count() == 0
    intents = [row for row in scene.db.query(RecommendationEvent).filter_by(
        recommendation_id=scene.rec.id).all()
        if (row.event_data or {}).get('private_notice_intent')]
    assert len(intents) == 1
    assert intents[0].event_data['private_notice_intent']['state'] == 'pending'

    # Worker restart: neither notice is lost; each is delivered once.
    fresh = PublicationOutboxService(scene.repo, scene.notifier)
    await fresh.process_due_once()
    scene.db.expire_all()
    assert scene.db.get(PublicationDelivery, channel_rows[0].id).status == 'SENT'
    analyst_rows = scene.db.query(PublicationDelivery).filter_by(
        recommendation_id=scene.rec.id, telegram_channel_id=ANALYST_CHAT,
        operation='FOLLOWER_NOTICE').all()
    assert len(analyst_rows) == 1 and analyst_rows[0].status == 'SENT'
    assert 'الهدف الأخير' in analyst_rows[0].payload_json['text']
    texts = _private_texts(scene)
    assert len(texts) == 1 and 'الهدف الأخير' in texts[0]
    await fresh.process_due_once()
    assert len(_private_texts(scene)) == 1
