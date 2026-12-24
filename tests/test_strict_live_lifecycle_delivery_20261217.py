"""Real outbox storage and Telegram adapter, with only the Telegram transport replaced."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest, TimedOut

from capitalguard.infrastructure.db.models import PublicationDelivery, PublishedMessage, User
from capitalguard.infrastructure.notify.telegram import TelegramNotifier
from tests.test_publication_outbox import (
    PublicationOutboxService, RecommendationRepository, _recommendation, _session_scope_for,
)

from tests.test_reconcile_independent_session import registry  # noqa: F401 (independent real sessions)

CHANNEL = -1001
# Outputs-C unconfirmed-delivery alarm recipients, pinned per test: the
# alarm is a private send on the same bot transport as the channel
# reply, so ambient admin/analyst state from a randomised suite must
# never decide whether (or to whom) it fires here.
ANALYST_CHAT = 987002
ADMIN_CHAT = 987001


class WorkerInterrupted(BaseException):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize('market', ['Spot', 'Futures'])
@pytest.mark.parametrize('operation', ['REPLY', 'CLOSE'])
@pytest.mark.parametrize('case', ['sent', 'absent', 'invalid', 'ambiguous_binding', 'missing_create', 'conflicting_create', 'changed_create', 'changed', 'deleted_on_telegram', 'ambiguous', 'crash', 'legacy_retry'])
async def test_live_channel_notice_never_falls_back_or_resends(db_session, monkeypatch, market, operation, case):
    from capitalguard.config import settings
    monkeypatch.setattr(settings, 'TELEGRAM_ADMIN_CHAT_ID', str(ADMIN_CHAT))
    analyst = User(telegram_user_id=ANALYST_CHAT, is_active=True)
    db_session.add(analyst)
    db_session.flush()
    rec = _recommendation(db_session)
    rec.analyst_id = analyst.id
    rec.market = market
    repo = RecommendationRepository()
    notifier = TelegramNotifier.__new__(TelegramNotifier)
    # The transport failure belongs to the channel notice only: the
    # private unconfirmed alarm on the same bot must still land, or
    # this test would pin a broken alarm instead of the C contract.
    channel_attempts = {'count': 0}

    async def transport(**kwargs):
        if kwargs.get('chat_id') == CHANNEL:
            channel_attempts['count'] += 1
            if case == 'deleted_on_telegram':
                raise BadRequest('Message to be replied not found')
            if case == 'ambiguous':
                raise TimedOut()
            if case == 'crash' and channel_attempts['count'] == 1:
                raise WorkerInterrupted()
        return SimpleNamespace(message_id=603, chat=SimpleNamespace(id=kwargs.get('chat_id')))

    send = AsyncMock(side_effect=transport)
    notifier.bot = SimpleNamespace(send_message=send)
    notifier._bot_username = "FixtureBot"
    outbox = PublicationOutboxService(repo, notifier)
    monkeypatch.setattr('capitalguard.application.services.publication_outbox_service.session_scope',
                        lambda: _session_scope_for(db_session))
    if case != 'absent':
        anchor = PublishedMessage(recommendation_id=rec.id, telegram_channel_id=CHANNEL,
                                  telegram_message_id=0 if case == 'invalid' else 501)
        db_session.add(anchor)
        if case == 'ambiguous_binding':
            db_session.add(PublishedMessage(recommendation_id=rec.id, telegram_channel_id=CHANNEL,
                                            telegram_message_id=502))
    if case != 'missing_create':
        create, = outbox.enqueue_create_deliveries(db_session, rec.id, [CHANNEL])
        create.status, create.telegram_message_id = 'SENT', 502 if case == 'conflicting_create' else 501
    delivery = outbox.enqueue_operation(db_session, rec.id, [CHANNEL], operation, 'event:1', {'text': 'move'})[0]
    did, rid = delivery.id, rec.id
    if case == 'changed_create':
        # Same bound post, but a different CREATE database row. This is not the original proof.
        create.status = 'FAILED'
        db_session.add(PublicationDelivery(recommendation_id=rid, telegram_channel_id=CHANNEL,
                                         operation='CREATE', status='SENT', telegram_message_id=501,
                                         idempotency_key='test:replacement-create'))
    if case == 'changed':
        anchor.telegram_message_id = 502
    if case == 'legacy_retry':
        delivery.payload_json = {'text': 'move'}
        delivery.attempts = 1
        delivery.status = 'RETRY'
    db_session.commit()
    if case == 'crash':
        with pytest.raises(WorkerInterrupted):
            await outbox._deliver_one(did, outbox._load_delivery_entity(rid))
        row = db_session.get(PublicationDelivery, did)
        assert row.status == 'PROCESSING' and row.attempts == 1
        row.updated_at = datetime.now(timezone.utc) - timedelta(minutes=20)
        db_session.commit()
    else:
        await outbox._deliver_one(did, outbox._load_delivery_entity(rid))
    restarted = PublicationOutboxService(repo, notifier)
    await restarted.process_due_once()
    await restarted._deliver_one(did, restarted._load_delivery_entity(rid), allow_failed_retry=True)
    db_session.expire_all()
    row = db_session.get(PublicationDelivery, did)
    # Channel notice and private alarm share one bot transport: judge
    # them separately. The legacy-retry guard (and every anchor block)
    # must make zero channel contacts; an unconfirmed outcome instead
    # owes exactly one durable private alarm per pinned recipient
    # (analyst + owner), delivered by the restarted sweep, never a
    # channel re-send.
    channel_calls = [call for call in send.await_args_list
                     if call.kwargs.get('chat_id') == CHANNEL]
    private_calls = [call for call in send.await_args_list
                     if call.kwargs.get('chat_id') != CHANNEL]
    if case in {'sent', 'deleted_on_telegram', 'ambiguous', 'crash'}:
        assert len(channel_calls) == 1
        kwargs = channel_calls[0].kwargs
        assert kwargs['reply_parameters'].message_id == 501
        assert kwargs['reply_parameters'].allow_sending_without_reply is False
        assert 'allow_sending_without_reply' not in kwargs
        # Face 2k: event replies carry no buttons at all.
        assert 'reply_markup' not in kwargs
    else:
        assert channel_calls == []
    alarms = (db_session.query(PublicationDelivery)
              .filter_by(recommendation_id=rid, operation='DELIVERY_ALERT')
              .order_by(PublicationDelivery.telegram_channel_id).all())
    if case in {'ambiguous', 'crash', 'legacy_retry'}:
        assert sorted(call.kwargs['chat_id'] for call in private_calls) == [ADMIN_CHAT, ANALYST_CHAT]
        for call in private_calls:
            assert 'reply_parameters' not in call.kwargs
            assert 'إسقاط غير مثبت' in call.kwargs['text']
            assert 'move' not in call.kwargs['text']
        assert [(alarm.telegram_channel_id, alarm.status, alarm.attempts) for alarm in alarms] == [
            (ADMIN_CHAT, 'SENT', 1), (ANALYST_CHAT, 'SENT', 1)]
        assert all(alarm.payload_json.get('alarm_kind') == 'unconfirmed'
                   and alarm.payload_json.get('alarm_for_delivery_id') == did
                   for alarm in alarms)
    else:
        assert private_calls == []
        assert alarms == []
    if case == 'sent':
        assert (row.status, row.telegram_message_id, row.attempts) == ('SENT', 501, 1)
        assert row.sent_at and row.last_error is None
        assert row.payload_json['telegram_reply_message_id'] == 603
    else:
        # Exactly the one original attempt stands: the legacy guard
        # seals without claiming, and no restart/failed-retry re-sends.
        assert row.status == 'FAILED' and row.sent_at is None and row.attempts == 1
        expected = ('LIVE_LIFECYCLE_REPLY_ANCHOR_BLOCKED'
                    if case in {'absent', 'invalid', 'ambiguous_binding', 'missing_create', 'conflicting_create', 'changed_create', 'changed', 'deleted_on_telegram'}
                    else 'LIVE_LIFECYCLE_REPLY_UNCONFIRMED')
        assert row.last_error == expected


def test_same_channel_event_cannot_enqueue_both_reply_and_close(db_session):
    rec = _recommendation(db_session)
    service = PublicationOutboxService(RecommendationRepository(), None)
    db_session.add(PublishedMessage(recommendation_id=rec.id, telegram_channel_id=CHANNEL, telegram_message_id=501))
    a, = service.enqueue_operation(db_session, rec.id, [CHANNEL], 'REPLY', 'same-event', {'text': 'first'})
    b, = service.enqueue_operation(db_session, rec.id, [CHANNEL], 'CLOSE', 'same-event', {'text': 'second'})
    assert a.id == b.id
    assert a.payload_json['text'] == 'first'



@pytest.mark.asyncio
@pytest.mark.parametrize('market', ['Spot', 'Futures'])
@pytest.mark.parametrize('anchor_problem', ['invalid', 'deleted_after_create', 'contradicts_create'])
async def test_missing_original_blocks_notice_not_first_tick_financial_commit(registry, monkeypatch, market, anchor_problem):
    from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent, RecommendationStatusEnum
    from tests.test_alert_loop_lifecycle_e2e import _Env, TP2

    monkeypatch.setenv('ALERT_SPOT_FEED_ENABLED', '1')
    monkeypatch.setenv('ALERT_SCALAR_SPOT_CUTOVER_UTC', '2020-01-01T00:00:00Z')
    env = _Env(registry, 'LONG', RecommendationStatusEnum.ACTIVE, '100', '90', TP2, True, market=market)
    anchor = env.s.query(PublishedMessage).filter_by(recommendation_id=env.rec_id).one()
    if anchor_problem == 'invalid':
        anchor.telegram_message_id = 0
    else:
        create, = env.outbox.enqueue_create_deliveries(env.s, env.rec_id, [anchor.telegram_channel_id])
        create.status, create.telegram_message_id = 'SENT', 20
        if anchor_problem == 'deleted_after_create':
            env.s.delete(anchor)
        else:
            anchor.telegram_message_id = 21
    env.s.commit()
    send = AsyncMock()
    notifier = TelegramNotifier.__new__(TelegramNotifier)
    notifier.bot = SimpleNamespace(send_message=send)
    notifier._bot_username = "FixtureBot"
    env.outbox.notifier = notifier
    await env.start()
    try:
        await env.feed('88', '89', key=f'BTCUSDT:{market}')
        with registry() as fresh:
            assert fresh.get(Recommendation, env.rec_id).status == RecommendationStatusEnum.CLOSED
            assert [ev.event_type for ev in fresh.query(RecommendationEvent).filter_by(
                recommendation_id=env.rec_id).all()] == ['FINAL_CLOSE']
            notice = fresh.query(PublicationDelivery).filter_by(recommendation_id=env.rec_id, operation='CLOSE').one()
            did = notice.id
            assert notice.status == 'PENDING'
        await env.outbox._deliver_one(did, env.outbox._load_delivery_entity(env.rec_id))
        with registry() as fresh:
            notice = fresh.get(PublicationDelivery, did)
            assert (notice.status, notice.last_error, notice.sent_at) == ('FAILED', 'LIVE_LIFECYCLE_REPLY_ANCHOR_BLOCKED', None)
        send.assert_not_awaited()
    finally:
        await env.stop()


def test_existing_private_ops_counters_show_only_named_live_delivery_totals(db_session):
    from capitalguard.application.services.historical_inspect_service import ops_counters

    rec = _recommendation(db_session)
    svc = PublicationOutboxService(RecommendationRepository(), None)
    for n, reason in enumerate(('LIVE_LIFECYCLE_REPLY_ANCHOR_BLOCKED', 'LIVE_LIFECYCLE_REPLY_UNCONFIRMED',
                                'ORDERED_SPOT_SEND_UNCONFIRMED')):
        row, = svc.enqueue_operation(db_session, rec.id, [CHANNEL], 'REPLY', f'ev:{n}', {'text': 'private body'})
        row.status = 'FAILED'
        row.last_error = reason
    db_session.flush()
    display = ops_counters(db_session)
    line, = [line for line in display.splitlines() if line.startswith('live_lifecycle_notices: ')]
    assert line == ('live_lifecycle_notices: LIVE_LIFECYCLE_REPLY_ANCHOR_BLOCKED=1 | '
                    'LIVE_LIFECYCLE_REPLY_UNCONFIRMED=1')
    assert 'private body' not in display
