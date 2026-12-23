"""Reviewer HOLD (fourth review) fixes for outputs-C at d9a917b2:
recovered private-notice ordering must follow the financial event, not
the delivery row id, in every audience (follower linked to a
recommendation, personal trade, analyst).

Case 1: a follower trade linked to a recommendation — supersede ran
before user_trade_id was stamped on the recovered row, so the saved
final-target notice for that trade was invisible and the old activation
could be sent beside it.

Case 2: activation and final-target deposits both fail, so both intents
carry the same delivery-id watermark; recovering the activation first
made its new row id look newer than the final target and dropped the
final target itself."""
from decimal import Decimal

import pytest

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.infrastructure.db.models import (
    PublicationDelivery, RecommendationEvent, User, UserTrade, UserTradeEvent,
    UserTradeStatusEnum)
from tests.test_outputs_c_review_fixes_20261223 import (
    ANALYST_CHAT, _personal_trade, _publish, scene)  # noqa: F401

FOLLOWER_CHAT = 555003


def _private_texts(scene):
    return [call.args[1] for call in scene.notifier.send_private_text.await_args_list]


def _life(scene):
    life = LifecycleService(repo=scene.repo, notifier=scene.notifier,
                            outbox_service=scene.outbox)
    life.alert_service = None
    return life


def _follower_trade(scene):
    follower = User(telegram_user_id=FOLLOWER_CHAT, is_active=True)
    scene.db.add(follower)
    scene.db.flush()
    trade = UserTrade(user_id=follower.id,
                      source_recommendation_id=scene.rec.id,
                      source_type="TRACKED_RECOMMENDATION",
                      asset="BTCUSDT", side="LONG",
                      entry=Decimal("100000"), stop_loss=Decimal("95000"),
                      targets=[{"price": "110000", "close_percent": 50.0},
                               {"price": "120000", "close_percent": 50.0}],
                      status=UserTradeStatusEnum.PENDING_ACTIVATION,
                      open_size_percent=Decimal("100"))
    scene.db.add(trade)
    scene.db.commit()
    return trade


def _boom_private(scene):
    original = scene.outbox.enqueue_private_notice

    def boom(*args, **kwargs):
        raise RuntimeError('staging insert failed')

    scene.outbox.enqueue_private_notice = boom
    return original


async def _stage_trade_event(scene, life, trade, event_type, title):
    """One financial event + its staged private notice, committed."""
    scene.db.add(UserTradeEvent(user_trade_id=trade.id, event_type=event_type,
                                event_data={"mode": "AUTO"}))
    life._stage_trade_notice(scene.db, trade, title, "الأصل: BTCUSDT", mode="AUTO")
    await life._commit_and_dispatch(scene.db, trade, rebuild_alerts=False)


@pytest.mark.asyncio
async def test_follower_linked_recovered_activation_never_sent_beside_final(scene):
    trade = _follower_trade(scene)
    life = _life(scene)
    original = _boom_private(scene)
    await _stage_trade_event(scene, life, trade, "ACTIVATED", "▶️ تفعّلت الصفقة")
    scene.outbox.enqueue_private_notice = original
    intent_row = scene.db.query(UserTradeEvent).filter_by(
        user_trade_id=trade.id, event_type='PRIVATE_NOTICE_INTENT').one()
    assert intent_row.event_data['private_notice_intent']['state'] == 'pending'

    # The final-target event happens later and its private notice for
    # this follower trade is saved pending, waiting for the worker.
    final = scene.outbox.enqueue_private_notice(
        scene.db, recipient_chat_id=FOLLOWER_CHAT,
        text='🏁 تحقّق الهدف الأخير\nالأصل: BTCUSDT',
        event_key='final-target', recommendation_id=scene.rec.id,
        user_trade_id=trade.id,
        payload={'supersede_scope': f'trade:{trade.id}'})
    scene.db.commit()
    assert final.status == 'PENDING' and final.user_trade_id == trade.id

    fresh = PublicationOutboxService(scene.repo, scene.notifier)
    await fresh.process_due_once()
    scene.db.expire_all()
    assert scene.db.get(PublicationDelivery, final.id).status == 'SENT'
    texts = _private_texts(scene)
    assert len(texts) == 1 and 'الهدف الأخير' in texts[0]
    assert not any('تفعّلت الصفقة' in text for text in texts)
    recovered = [row for row in scene.db.query(PublicationDelivery).filter_by(
        user_trade_id=trade.id, operation='FOLLOWER_NOTICE').all()
        if row.id != final.id]
    assert len(recovered) == 1
    assert recovered[0].status == 'FAILED'
    assert recovered[0].payload_json.get('superseded_by') == final.id
    intent = scene.db.get(UserTradeEvent, intent_row.id).event_data['private_notice_intent']
    assert intent['state'] == 'superseded'
    await fresh.process_due_once()
    assert len(_private_texts(scene)) == 1  # nothing more, ever


@pytest.mark.asyncio
@pytest.mark.parametrize("linked", [False, True])
async def test_both_deposits_fail_only_final_target_sent_after_restart(scene, linked):
    trade = _follower_trade(scene) if linked else _personal_trade(scene)
    chat = FOLLOWER_CHAT if linked else ANALYST_CHAT
    life = _life(scene)
    original = _boom_private(scene)
    await _stage_trade_event(scene, life, trade, "ACTIVATED", "▶️ تفعّلت الصفقة")
    await _stage_trade_event(scene, life, trade, "TP1_HIT", "🏁 تحقّق الهدف الأخير")
    scene.outbox.enqueue_private_notice = original
    intents = scene.db.query(UserTradeEvent).filter_by(
        user_trade_id=trade.id, event_type='PRIVATE_NOTICE_INTENT').all()
    assert len(intents) == 2
    assert all(row.event_data['private_notice_intent']['state'] == 'pending'
               for row in intents)
    assert scene.db.query(PublicationDelivery).filter_by(
        telegram_channel_id=chat, operation='FOLLOWER_NOTICE').count() == 0

    # Worker restart: both intents recover in one sweep; the final
    # target alone is sent, the activation is superseded by it.
    fresh = PublicationOutboxService(scene.repo, scene.notifier)
    await fresh.process_due_once()
    scene.db.expire_all()
    texts = _private_texts(scene)
    assert len(texts) == 1 and 'الهدف الأخير' in texts[0]
    assert not any('تفعّلت الصفقة' in text for text in texts)
    notices = scene.db.query(PublicationDelivery).filter_by(
        user_trade_id=trade.id, operation='FOLLOWER_NOTICE').all()
    assert len(notices) == 2
    sent = [row for row in notices if row.status == 'SENT']
    dropped = [row for row in notices if row.status == 'FAILED']
    assert len(sent) == 1 and 'الهدف الأخير' in sent[0].payload_json['text']
    assert len(dropped) == 1
    assert dropped[0].payload_json.get('superseded_by') == sent[0].id
    states = sorted(
        scene.db.get(UserTradeEvent, row.id).event_data['private_notice_intent']['state']
        for row in intents)
    assert states == ['enqueued', 'superseded']
    await fresh.process_due_once()
    assert len(_private_texts(scene)) == 1  # nothing more, ever


@pytest.mark.asyncio
async def test_analyst_both_deposits_fail_only_final_target_sent_after_restart(scene):
    await _publish(scene)
    life = _life(scene)
    original = scene.outbox.enqueue_operation

    def boom(session, recommendation_id, channel_ids, operation, event_key,
             payload=None, **kwargs):
        if operation == 'FOLLOWER_NOTICE':
            raise RuntimeError('analyst private insert failed')
        return original(session, recommendation_id, channel_ids, operation,
                        event_key, payload=payload, **kwargs)

    scene.outbox.enqueue_operation = boom
    scene.db.add(RecommendationEvent(
        recommendation_id=scene.rec.id, event_type='ACTIVATED',
        event_data={'price': '100000'}))
    scene.db.flush()
    await life.notify_reply(
        scene.rec.id, '▶️ BTCUSDT — تفعّلت التوصية', scene.db, operation='REPLY')
    scene.db.add(RecommendationEvent(
        recommendation_id=scene.rec.id, event_type='TP2_HIT',
        event_data={'price': '120000'}))
    scene.db.flush()
    await life.notify_reply(
        scene.rec.id, '🏁 BTCUSDT — تحقّق الهدف الأخير', scene.db, operation='REPLY')
    scene.outbox.enqueue_operation = original
    scene.db.expire_all()
    assert scene.db.query(PublicationDelivery).filter_by(
        recommendation_id=scene.rec.id, telegram_channel_id=ANALYST_CHAT,
        operation='FOLLOWER_NOTICE').count() == 0
    intents = [row for row in scene.db.query(RecommendationEvent).filter_by(
        recommendation_id=scene.rec.id).all()
        if (row.event_data or {}).get('private_notice_intent')]
    assert len(intents) == 2
    assert all(row.event_data['private_notice_intent']['state'] == 'pending'
               for row in intents)

    fresh = PublicationOutboxService(scene.repo, scene.notifier)
    await fresh.process_due_once()
    scene.db.expire_all()
    texts = _private_texts(scene)
    assert len(texts) == 1 and 'الهدف الأخير' in texts[0]
    assert not any('تفعّلت التوصية' in text for text in texts)
    notices = scene.db.query(PublicationDelivery).filter_by(
        recommendation_id=scene.rec.id, telegram_channel_id=ANALYST_CHAT,
        operation='FOLLOWER_NOTICE').all()
    assert len(notices) == 2
    sent = [row for row in notices if row.status == 'SENT']
    dropped = [row for row in notices if row.status == 'FAILED']
    assert len(sent) == 1 and 'الهدف الأخير' in sent[0].payload_json['text']
    assert len(dropped) == 1
    assert dropped[0].payload_json.get('superseded_by') == sent[0].id
    await fresh.process_due_once()
    assert len(_private_texts(scene)) == 1  # nothing more, ever
