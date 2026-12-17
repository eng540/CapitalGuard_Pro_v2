from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from capitalguard.application.services import spot_administrative_closure as projection
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.infrastructure.db.models import PublicationDelivery
from capitalguard.interfaces.telegram import admin_commands
from tests.test_stage_e2_analyst_dossier import _publish, _rec, _user


@pytest.mark.parametrize('stored,expected', [(None,None),(True,None),(20,None),(42,42)])
def test_exact_owned_read_keeps_anchor_separate_from_reply_and_is_nonmutating(db_session, monkeypatch, stored, expected):
    db = db_session
    actor, other, channel, anchor = 91201, 91202, -665001, 20
    owner = _user(db, actor)
    _user(db, other)
    rec = _rec(db, owner, 'EXACT-RECEIPT')
    event = rec.events[0].id
    _publish(db, rec, channel, anchor)
    original = db.query(PublicationDelivery).one()
    data = {'lifecycle_reply_to': anchor, 'lifecycle_reply_create_id': original.id, 'text':'PRIVATE-PAYLOAD'}
    if stored is not None:
        data['telegram_reply_message_id'] = stored
    notice = PublicationDelivery(recommendation_id=rec.id, telegram_channel_id=channel, telegram_message_id=anchor,
        operation='REPLY', status='SENT', attempts=1, sent_at=datetime(2026,12,17,15,23,tzinfo=timezone.utc),
        last_error='PRIVATE-ERROR', payload_json=data,
        idempotency_key=PublicationOutboxService._key(rec.id, channel, 'LIFECYCLE_NOTICE', f'event:{event}'))
    db.add(notice); db.flush()
    write = Mock(side_effect=AssertionError('read attempted a write session'))
    monkeypatch.setattr(projection, 'independent_write_session', write)
    monkeypatch.setattr(projection, 'independent_read_session', lambda: nullcontext(db))
    read = projection.exact_channel_receipt
    scope = (rec.id, event, channel, anchor)
    review = read(*scope, actor=actor)
    assert set(review) == {'key'}
    key = review['key']
    assert read(*scope, actor=other, key=key) is None
    assert read(*scope, actor=actor, key='0'*64) is None
    assert read(rec.id, event+1, channel, anchor, actor=actor, key=key) is None
    assert read(rec.id, event, channel, anchor+1, actor=actor, key=key) is None
    assert read(rec.id, event, channel-1, anchor, actor=actor, key=key) is None
    assert read(*scope, actor=actor, key=key) == {'rec_id':rec.id, 'event_id':event, 'channel_id':channel,
        'original_post_id':anchor, 'reply_message_id':expected, 'delivery_status':'SENT',
        'attempts':1, 'sent_at':'2026-12-17T15:23:00+00:00'}
    assert db.query(PublicationDelivery).count() == 2 and notice.payload_json == data
    assert not db.dirty and not db.new and not db.deleted
    write.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('actor,chat_type,allowed', [(77,'private',True),(99,'private',False),(77,'group',False)])
async def test_existing_admin_command_stays_actor_and_private_chat_bound(monkeypatch, actor, chat_type, allowed):
    monkeypatch.setattr(admin_commands.settings, 'TELEGRAM_ADMIN_CHAT_ID', '77')
    reader = Mock(return_value={'rec_id':1,'event_id':2,'original_post_id':3,'reply_message_id':4,
        'delivery_status':'SENT','attempts':1,'sent_at':'2026-12-17T15:23:00+00:00'})
    monkeypatch.setattr(projection, 'exact_channel_receipt', reader)
    send = AsyncMock()
    await admin_commands.close_stale_recommendations_cmd(NS(effective_user=NS(id=actor),
        effective_chat=NS(type=chat_type), effective_message=NS(reply_text=send)),
        NS(args=['receipt_read:1:2:-600:3:' + 'a'*64]))
    if allowed:
        reader.assert_called_once_with(1,2,-600,3,actor=77,key='a'*64)
        assert 'مرسى 3' in send.await_args.args[0] and 'معرف الرد 4' in send.await_args.args[0]
        assert 'a'*64 not in send.await_args.args[0] and '-600' not in send.await_args.args[0]
    else:
        reader.assert_not_called()
        send.assert_not_awaited()


@pytest.mark.asyncio
async def test_durable_reply_includes_verified_event_to_ack_and_transport_intervals(db_session, monkeypatch):
    from datetime import timedelta
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    db=db_session; actor,channel,anchor=91201,-665001,20
    owner=_user(db,actor); rec=_rec(db,owner,'TIMED-EXACT-RECEIPT')
    record=rec.events[0]; record.event_timestamp=datetime.now(timezone.utc)-timedelta(milliseconds=100)
    _publish(db,rec,channel,anchor)
    notifier=Mock(post_notification_reply=AsyncMock(return_value=42))
    repo=RecommendationRepository(); svc=PublicationOutboxService(repo,notifier)
    item,=svc.enqueue_operation(db,rec.id,[channel],'REPLY',f'event:{record.id}',{'text':'synthetic reply'})
    db.commit()
    monkeypatch.setattr('capitalguard.application.services.publication_outbox_service.session_scope', lambda:nullcontext(db))
    monkeypatch.setattr(projection,'independent_read_session',lambda:nullcontext(db))
    assert (await svc._deliver_one(item.id,repo._to_entity(rec)))['bucket']=='success'
    scope=(rec.id,record.id,channel,anchor)
    view=projection.exact_channel_receipt(*scope,actor=actor)
    receipt=projection.exact_channel_receipt(*scope,actor=actor,key=view['key'])
    assert receipt['reply_message_id']==42 and receipt['attempts']==1
    timing=receipt['timing']
    assert timing['event_to_ack_ms']>=100
    assert timing['telegram_call_ms']>=0 and timing['telegram_return_to_ack_ms']>=0
    assert timing['claim_to_request_ms']>=0
    notifier.post_notification_reply.assert_awaited_once()
