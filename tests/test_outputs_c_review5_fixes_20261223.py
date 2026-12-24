"""Reviewer HOLD (fifth review) fixes for outputs-C at 20ce07c8.

1) Analyst-edit grouping after recovery: stop-edit and targets-edit
   deposits both fail inside the 60-second window; recovery enqueues
   the newer targets edit first and then dropped the older stop edit
   before merging its content, so the one grouped message carried the
   targets only.

2) Legacy counterpart rows: a saved private notice whose payload names
   its trade scope (``trade:<id>``) but whose ``user_trade_id`` column
   is still NULL must still be matched as the counterpart of a newer /
   older notice for that trade, in both supersede directions.
"""
from datetime import datetime, timedelta, timezone

import pytest

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.infrastructure.db.models import (
    PublicationDelivery, RecommendationEvent)
from tests.test_outputs_c_review_fixes_20261223 import (
    ANALYST_CHAT, _personal_trade, _publish, scene)  # noqa: F401


def _private_texts(scene):
    return [call.args[1] for call in scene.notifier.send_private_text.await_args_list]


@pytest.mark.asyncio
async def test_both_analyst_edit_deposits_fail_one_grouped_message_after_restart(scene):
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

    scene.outbox.enqueue_operation = boom
    scene.db.add(RecommendationEvent(
        recommendation_id=scene.rec.id, event_type='SL_UPDATED',
        event_data={'old': '95000', 'new': '96000'}))
    scene.db.flush()
    await life.notify_reply(
        scene.rec.id,
        '✏️ #BTCUSDT LONG — عُدّل وقف الخسارة من 95,000 إلى 96,000', scene.db,
        notice_kind='analyst_edit',
        edits=[{'field': 'stop_loss', 'label': 'عُدّل وقف الخسارة',
                'before': '95,000', 'after': '96,000'}])
    scene.db.add(RecommendationEvent(
        recommendation_id=scene.rec.id, event_type='TP_UPDATED',
        event_data={'targets': ['115000', '120000']}))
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
    intents = [row for row in scene.db.query(RecommendationEvent).filter_by(
        recommendation_id=scene.rec.id).all()
        if (row.event_data or {}).get('private_notice_intent')]
    assert len(intents) == 2
    assert all(row.event_data['private_notice_intent']['state'] == 'pending'
               for row in intents)

    # Worker restart: both intents recover in one sweep; the grouping
    # window then elapses and exactly one private message is sent,
    # carrying BOTH the stop edit and the targets edit.
    fresh = PublicationOutboxService(scene.repo, scene.notifier)
    await fresh.process_due_once()
    scene.db.expire_all()
    notices = scene.db.query(PublicationDelivery).filter_by(
        recommendation_id=scene.rec.id, telegram_channel_id=ANALYST_CHAT,
        operation='FOLLOWER_NOTICE').all()
    assert len(notices) == 2
    for row in notices:
        if row.status == 'PENDING':
            row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    scene.db.commit()
    await fresh.process_due_once()
    scene.db.expire_all()
    texts = _private_texts(scene)
    assert len(texts) == 1
    assert 'وقف الخسارة' in texts[0] and '95,000' in texts[0] and '96,000' in texts[0]
    assert 'الأهداف' in texts[0] and '115,000' in texts[0]
    sent = [row for row in notices if row.status == 'SENT']
    dropped = [row for row in notices if row.status == 'FAILED']
    assert len(sent) == 1 and len(dropped) == 1
    assert dropped[0].payload_json.get('superseded_by') == sent[0].id
    fields = {edit['field'] for edit in sent[0].payload_json.get('edits') or []}
    assert fields == {'stop_loss', 'targets'}
    await fresh.process_due_once()
    assert len(_private_texts(scene)) == 1  # nothing more, ever


def _legacy_trade_notice(scene, trade, *, seq, text, key):
    """A saved notice from before the linkage stamp: the payload names
    the trade scope, the user_trade_id column is still NULL."""
    row = PublicationDelivery(
        recommendation_id=scene.rec.id, user_trade_id=None,
        telegram_channel_id=ANALYST_CHAT, operation='FOLLOWER_NOTICE',
        status='PENDING', idempotency_key=key,
        payload_json={'text': text, 'supersede_scope': f'trade:{trade.id}',
                      'notice_event_seq': seq},
        next_attempt_at=datetime.now(timezone.utc))
    scene.db.add(row)
    scene.db.commit()
    return row


def test_legacy_scope_row_with_null_trade_column_blocks_older_notice(scene):
    trade = _personal_trade(scene)
    legacy = _legacy_trade_notice(
        scene, trade, seq=200, key='legacy:final',
        text='🏁 تحقّق الهدف الأخير\nالأصل: BTCUSDT')
    older = scene.outbox.enqueue_private_notice(
        scene.db, recipient_chat_id=ANALYST_CHAT,
        text='▶️ تفعّلت الصفقة\nالأصل: BTCUSDT',
        event_key='activation', recommendation_id=scene.rec.id,
        user_trade_id=trade.id,
        payload={'supersede_scope': f'trade:{trade.id}',
                 'notice_event_seq': 100})
    scene.db.commit()
    assert older.status == 'FAILED'
    assert older.payload_json.get('superseded_by') == legacy.id
    scene.db.expire_all()
    assert scene.db.get(PublicationDelivery, legacy.id).status == 'PENDING'


def test_legacy_scope_row_with_null_trade_column_superseded_by_newer_notice(scene):
    trade = _personal_trade(scene)
    legacy = _legacy_trade_notice(
        scene, trade, seq=100, key='legacy:activation',
        text='▶️ تفعّلت الصفقة\nالأصل: BTCUSDT')
    newer = scene.outbox.enqueue_private_notice(
        scene.db, recipient_chat_id=ANALYST_CHAT,
        text='🏁 تحقّق الهدف الأخير\nالأصل: BTCUSDT',
        event_key='final-target', recommendation_id=scene.rec.id,
        user_trade_id=trade.id,
        payload={'supersede_scope': f'trade:{trade.id}',
                 'notice_event_seq': 200})
    scene.db.commit()
    assert newer.status == 'PENDING'
    scene.db.expire_all()
    legacy = scene.db.get(PublicationDelivery, legacy.id)
    assert legacy.status == 'FAILED'
    assert legacy.payload_json.get('superseded_by') == newer.id


def test_legacy_scope_row_of_another_trade_never_matches(scene):
    trade = _personal_trade(scene)
    other = _personal_trade(scene)
    legacy = _legacy_trade_notice(
        scene, other, seq=200, key='legacy:other-final',
        text='🏁 تحقّق الهدف الأخير\nالأصل: BTCUSDT')
    older = scene.outbox.enqueue_private_notice(
        scene.db, recipient_chat_id=ANALYST_CHAT,
        text='▶️ تفعّلت الصفقة\nالأصل: BTCUSDT',
        event_key='activation', recommendation_id=scene.rec.id,
        user_trade_id=trade.id,
        payload={'supersede_scope': f'trade:{trade.id}',
                 'notice_event_seq': 100})
    scene.db.commit()
    assert older.status == 'PENDING'
    scene.db.expire_all()
    assert scene.db.get(PublicationDelivery, legacy.id).status == 'PENDING'
