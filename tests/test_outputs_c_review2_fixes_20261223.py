"""Reviewer HOLD (second review) fixes for outputs-C at 07d4c8fe:
claim-time due condition and stale-read supersede under two real
PostgreSQL sessions, durable private-notice intent when staging insert
fails, and ordered-Spot destinations after replacement (the full
reconciliation stage proof lives in
test_ordered_spot_reconciliation_20261217)."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import event, text

from capitalguard.application.services import publication_outbox_service as pub
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.infrastructure.db.models import (
    PublicationDelivery, PublishedMessage, UserTradeEvent)
from tests.test_outputs_c_review_fixes_20261223 import (
    ANALYST_CHAT, CHANNEL, CHANNEL2, _entity, _personal_trade, _publish, scene)  # noqa: F401
from tests.test_publication_outbox_pg_concurrency import (
    CHANNEL as PG_CHANNEL, Notifier, StubRepo, _seed, pg, pg_engine, pg_url)  # noqa: F401


# --- 1a) two sessions: claim respects a committed 429 deferral

@pytest.mark.asyncio
async def test_pg_claim_respects_due_committed_by_other_session(pg, monkeypatch):
    rec_id, delivery_id = _seed(pg)  # CREATE, PENDING, due now
    notifier = Notifier()
    svc = PublicationOutboxService(StubRepo(), notifier)
    deferred = {'done': False}
    real_check = pub.is_native_spot_paper_revision

    def defer_in_other_session(revision):
        # Worker A has read the row as due; worker B (second session)
        # commits its 429 deferral before A reaches the claim.
        if not deferred['done']:
            deferred['done'] = True
            with pg.engine.begin() as conn:
                conn.execute(text(
                    "UPDATE publication_deliveries SET status='RETRY', attempts=1, "
                    "last_error='TELEGRAM_RETRY_AFTER', "
                    "next_attempt_at=now()+interval '1 hour' WHERE id=:i"),
                    {'i': delivery_id})
        return real_check(revision)

    monkeypatch.setattr(pub, 'is_native_spot_paper_revision', defer_in_other_session)
    result = await svc._deliver_one(delivery_id, SimpleNamespace(id=rec_id))
    assert deferred['done']
    assert result['bucket'] == 'skipped'
    assert result['item']['reason'] == 'Not due yet'
    assert notifier.calls == []  # zero Telegram contacts before the due instant
    with pg.scope() as session:
        row = session.get(PublicationDelivery, delivery_id)
        assert row.status == 'RETRY' and row.attempts == 1  # A did not claim/increment
        assert row.last_error == 'TELEGRAM_RETRY_AFTER'


# --- 1b) two sessions: stale read never drops a row just claimed

@pytest.mark.asyncio
async def test_pg_stale_read_never_drops_earlier_notice_claimed_by_other_session(pg):
    rec_id, create_id = _seed(pg)
    past = datetime.now(timezone.utc) - timedelta(minutes=1)
    with pg.scope() as session:
        create = session.get(PublicationDelivery, create_id)
        create.status, create.telegram_message_id = 'SENT', 20
        session.add(PublishedMessage(recommendation_id=rec_id,
                                     telegram_channel_id=PG_CHANNEL,
                                     telegram_message_id=20))
        earlier = PublicationDelivery(
            recommendation_id=rec_id, telegram_channel_id=PG_CHANNEL,
            operation='REPLY', status='PENDING', attempts=0,
            idempotency_key='review2:earlier', next_attempt_at=past,
            payload_json={'text': '✅ حدث أول', 'lifecycle_reply_to': 20})
        newer = PublicationDelivery(
            recommendation_id=rec_id, telegram_channel_id=PG_CHANNEL,
            operation='REPLY', status='PENDING', attempts=0,
            idempotency_key='review2:newer', next_attempt_at=past,
            payload_json={'text': '✅ حدث أحدث', 'lifecycle_reply_to': 20})
        session.add_all([earlier, newer])
        session.flush()
        earlier_id, newer_id = earlier.id, newer.id

    claimed = {'done': False}

    def claim_earlier_in_other_session(conn, cursor, statement, parameters, context, executemany):
        # Fire exactly after worker A's earlier-rows SELECT (its stale
        # read says PENDING): worker B claims that row and commits.
        # That SELECT excludes only the delivery itself (id !=):
        # between edit groups occurrence, not row id, decides who
        # is earlier, so it can no longer bound by id <.
        if claimed['done'] or 'publication_deliveries.id !=' not in statement:
            return
        claimed['done'] = True
        with pg.engine.begin() as other:
            other.execute(text(
                "UPDATE publication_deliveries SET status='PROCESSING', attempts=1 "
                "WHERE id=:i"), {'i': earlier_id})

    event.listen(pg.engine, 'after_cursor_execute', claim_earlier_in_other_session)
    try:
        notifier = MagicMock()
        notifier.bot_username = 'TestBot'
        notifier.post_notification_reply = AsyncMock(return_value=601)
        svc = PublicationOutboxService(StubRepo(), notifier)
        result = await svc._deliver_one(newer_id, SimpleNamespace(id=rec_id))
    finally:
        event.remove(pg.engine, 'after_cursor_execute', claim_earlier_in_other_session)

    assert claimed['done']
    assert result['bucket'] == 'skipped'
    assert result['item']['reason'] == 'Earlier live notice in flight'
    notifier.post_notification_reply.assert_not_awaited()  # newer never overtakes
    with pg.scope() as session:
        earlier = session.get(PublicationDelivery, earlier_id)
        assert earlier.status == 'PROCESSING' and earlier.attempts == 1  # not dropped
        assert earlier.last_error != pub.SUPERSEDED
        assert session.get(PublicationDelivery, newer_id).status == 'PENDING'


# --- 2) durable private-notice intent when the staging insert fails

def _break_enqueue(outbox):
    original = outbox.enqueue_private_notice

    def boom(*args, **kwargs):
        raise RuntimeError('staging insert failed')

    outbox.enqueue_private_notice = boom
    return original


@pytest.mark.asyncio
async def test_private_notice_intent_survives_staging_failure_and_crash(scene):
    from decimal import Decimal
    trade = _personal_trade(scene)
    life = LifecycleService(repo=scene.repo, notifier=scene.notifier,
                            outbox_service=scene.outbox)
    life.alert_service = None
    original = _break_enqueue(scene.outbox)
    await life.activate_pending_user_trade_async(
        str(ANALYST_CHAT), trade.id, Decimal('100000'), scene.db)
    # The event committed; the notice row could not be inserted, but a
    # durable pending intent committed with it. Nothing was direct-sent.
    intents = [e for e in scene.db.query(UserTradeEvent).filter_by(user_trade_id=trade.id).all()
               if (e.event_data or {}).get('private_notice_intent')]
    assert len(intents) == 1
    intent = intents[0].event_data['private_notice_intent']
    assert intent['state'] == 'pending' and 'تفعّلت الصفقة' in intent['title']
    assert scene.db.query(PublicationDelivery).filter_by(
        user_trade_id=trade.id, operation='FOLLOWER_NOTICE').count() == 0
    scene.notifier.send_private_text.assert_not_awaited()
    # Crash here (no fallback ran): a fresh worker recovers the intent,
    # enqueues under its event key and delivers exactly once.
    scene.outbox.enqueue_private_notice = original
    fresh = PublicationOutboxService(scene.repo, scene.notifier)
    await fresh.process_due_once()
    notices = scene.db.query(PublicationDelivery).filter_by(
        user_trade_id=trade.id, operation='FOLLOWER_NOTICE').all()
    assert len(notices) == 1 and notices[0].status == 'SENT'
    assert notices[0].payload_json.get('recovered_notice_intent') is True
    scene.db.expire_all()
    recovered = [e for e in scene.db.query(UserTradeEvent).filter_by(user_trade_id=trade.id).all()
                 if (e.event_data or {}).get('private_notice_intent')]
    assert recovered[0].event_data['private_notice_intent']['state'] == 'enqueued'
    assert scene.notifier.send_private_text.await_count == 1
    await fresh.process_due_once()
    assert scene.notifier.send_private_text.await_count == 1  # never duplicated


@pytest.mark.asyncio
async def test_private_notice_intent_for_follower_event(scene):
    trade = _personal_trade(scene)
    life = LifecycleService(repo=scene.repo, notifier=scene.notifier,
                            outbox_service=scene.outbox)
    life.alert_service = None
    follower_event = UserTradeEvent(user_trade_id=trade.id, event_type='TP1_HIT',
                                    event_data={'price': '110000'})
    scene.db.add(follower_event)
    scene.db.flush()
    life._stage_trade_notice(scene.db, trade, '✅ تحقّق الهدف 1', 'الأصل: BTCUSDT',
                             mode='AUTO', follower_event=follower_event)
    original = _break_enqueue(scene.outbox)
    life._stage_durable_notices(scene.db)
    scene.db.commit()  # event + intent commit; crash before any fallback
    scene.db.expire_all()
    stored = scene.db.get(UserTradeEvent, follower_event.id)
    assert stored.event_data == {'price': '110000'}  # event substance intact
    intent_row = scene.db.query(UserTradeEvent).filter_by(
        user_trade_id=trade.id, event_type='PRIVATE_NOTICE_INTENT').one()
    intent = intent_row.event_data['private_notice_intent']
    assert intent['state'] == 'pending'
    assert intent['event_key'] == f'follower-event:{follower_event.id}'
    assert intent['follower_event_id'] == follower_event.id
    scene.outbox.enqueue_private_notice = original
    fresh = PublicationOutboxService(scene.repo, scene.notifier)
    await fresh.process_due_once()
    assert scene.notifier.send_private_text.await_count == 1
    await fresh.process_due_once()
    assert scene.notifier.send_private_text.await_count == 1


# --- 3) ordered-Spot destinations: confirmed replacement, same channel only

@pytest.mark.asyncio
async def test_ordered_spot_destinations_accept_replacement_same_channel_only(scene):
    await _publish(scene)  # CREATE SENT at CHANNEL/501
    creates2, = scene.outbox.enqueue_create_deliveries(scene.db, scene.rec.id, [CHANNEL2])
    scene.db.commit()
    scene.notifier.post_to_channel = AsyncMock(return_value=(CHANNEL2, 601))
    assert (await scene.outbox._deliver_one(creates2.id, _entity(scene)))['bucket'] == 'success'
    replacement, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], 'REPLACE', 'replace:manual',
        payload={'replace_message_id': 501})
    scene.db.commit()
    # Unconfirmed replacement: destination is still the original card.
    assert LifecycleService.ordered_spot_published_destinations(
        scene.db, scene.rec.id) == [(CHANNEL2, 601), (CHANNEL, 501)]
    scene.notifier.post_to_channel = AsyncMock(return_value=(CHANNEL, 900))
    assert (await scene.outbox._deliver_one(replacement.id, _entity(scene)))['bucket'] == 'success'
    # Confirmed replacement in its own channel at its current published
    # id; the other channel keeps its original card.
    assert LifecycleService.ordered_spot_published_destinations(
        scene.db, scene.rec.id) == [(CHANNEL2, 601), (CHANNEL, 900)]
