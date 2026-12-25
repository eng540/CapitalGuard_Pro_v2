"""One-shot private lab observation; the ordinary outbox still owns every effect."""
import asyncio
import json
import logging
from threading import Event
from unittest.mock import Mock

import pytest

from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.infrastructure.db.models import PublicationDelivery, PublishedMessage
from tests.test_publication_outbox_pg_concurrency import (  # noqa: F401
    CHANNEL, Notifier, StubRepo, _seed, pg, pg_engine, pg_url,
)


def _samples(records):
    return [json.loads(record.args[0]) for record in records if record.msg == 'PublicationPickupTrace %s']


@pytest.mark.asyncio
async def test_trace_distinguishes_precommit_worker_busy_and_preclaim_wait(pg, monkeypatch, caplog):
    rec_id, create_id = _seed(pg, status='SENT')
    with pg.scope() as s:
        s.add(PublishedMessage(recommendation_id=rec_id, telegram_channel_id=CHANNEL, telegram_message_id=20))
        s.get(PublicationDelivery, create_id).telegram_message_id = 20
    notifier = Notifier()
    service = PublicationOutboxService(StubRepo(), notifier, pickup_trace_lab_channel=CHANNEL)
    caplog.set_level(logging.INFO)
    producer_open = Event()
    producer_can_commit = Event()
    initial_scan_entered = asyncio.Event()
    initial_scan_resume = asyncio.Event()
    sent = asyncio.Event()
    held_once = False
    actual_scan = service.process_due_once
    actual_load = service._load_delivery_entity

    async def scan(**kwargs):
        nonlocal held_once
        if not held_once:
            held_once=True
            initial_scan_entered.set()
            await initial_scan_resume.wait()
        return await actual_scan(**kwargs)

    def load(rec):
        # Measured by the real worker around the existing executor projection load.
        import time
        time.sleep(.06)
        return actual_load(rec)

    async def reply(channel, anchor, label, *, require_reply):
        assert (channel, anchor, require_reply)==(CHANNEL,20,True)
        assert __import__('re').fullmatch(r'SYNTHETIC_PRIVATE_NOTICE · #[0-9]+', label)
        sent.set()
        return 41

    monkeypatch.setattr(service,'process_due_once',scan)
    monkeypatch.setattr(service,'_load_delivery_entity',load)
    notifier.post_notification_reply=reply

    def producer():
        with pg.scope() as s:
            row = service.enqueue_operation(s, rec_id, [CHANNEL], 'REPLY','event:100',
                    {'text':'SYNTHETIC_PRIVATE_NOTICE'}, measure_pickup=True)[0]
            row_id=row.id
            producer_open.set()
            assert producer_can_commit.wait(4)
        return row_id

    await service.start(interval_seconds=60)
    try:
        await asyncio.wait_for(initial_scan_entered.wait(),2)
        running=asyncio.create_task(asyncio.to_thread(producer))
        assert await asyncio.to_thread(producer_open.wait,2)
        await asyncio.sleep(.06)
        assert not sent.is_set() and not _samples(caplog.records)
        producer_can_commit.set()
        row_id=await asyncio.wait_for(running,2)
        await asyncio.sleep(.06)
        assert not sent.is_set()
        initial_scan_resume.set()
        await asyncio.wait_for(sent.wait(),2)
        async with asyncio.timeout(2):
            while not _samples(caplog.records): await asyncio.sleep(.005)
    finally:
        producer_can_commit.set(); initial_scan_resume.set()
        await asyncio.wait_for(service.stop(),2)

    (trace,) = _samples(caplog.records)
    assert trace['delivery_id']==row_id and trace['status']=='MEASURED'
    assert trace['elapsed_us']['flush_to_outer_commit']>=50_000
    assert trace['elapsed_us']['outer_commit_to_scan']>=50_000
    assert trace['elapsed_us']['entity_load']>=50_000
    assert trace['elapsed_us']['claim_sql']>=0 and trace['elapsed_us']['claim_commit']>=0
    assert 'SYNTHETIC_PRIVATE_NOTICE' not in json.dumps(trace)
    assert str(CHANNEL) not in json.dumps(trace)
    with pg.scope() as s:
        row=s.get(PublicationDelivery,row_id)
        assert (row.status,row.attempts,row.payload_json['telegram_reply_message_id'])==('SENT',1,41)


def test_disabled_service_retains_no_probe_state():
    svc=PublicationOutboxService(Mock(),Mock())
    assert svc._pickup_trace is None


@pytest.mark.asyncio
async def test_probe_measures_actual_postgres_claim_lock_and_never_retries(pg, monkeypatch, caplog):
    import time
    from concurrent.futures import ThreadPoolExecutor

    rec_id, create_id = _seed(pg, status='SENT')
    with pg.scope() as s:
        s.add(PublishedMessage(recommendation_id=rec_id, telegram_channel_id=CHANNEL, telegram_message_id=20))
        s.get(PublicationDelivery, create_id).telegram_message_id=20
    notifier = Notifier()
    service = PublicationOutboxService(StubRepo(), notifier, pickup_trace_lab_channel=CHANNEL)
    caplog.set_level(logging.INFO)
    with pg.scope() as s:
        row_id=service.enqueue_operation(s,rec_id,[CHANNEL],'REPLY','event:101',{'text':'lock-test'},measure_pickup=True)[0].id
    lock_now, acquired, claim_started = Event(), Event(), Event()
    original_load = service._load_delivery_entity
    original_mark = service._pickup_trace.mark
    calls=[]

    async def reply(channel, anchor, label, *, require_reply):
        calls.append((channel, anchor, label, require_reply))
        return 41

    notifier.post_notification_reply=reply

    def locker():
        assert lock_now.wait(4)
        with pg.scope() as s:
            s.query(PublicationDelivery).filter_by(id=row_id).with_for_update().one()
            acquired.set()
            assert claim_started.wait(4)
            time.sleep(.09)

    def load(rec):
        result=original_load(rec)
        lock_now.set()
        assert acquired.wait(4)
        return result

    def mark(delivery, phase):
        original_mark(delivery, phase)
        if phase=='claim_started': claim_started.set()

    monkeypatch.setattr(service,'_load_delivery_entity',load)
    monkeypatch.setattr(service._pickup_trace,'mark',mark)
    with ThreadPoolExecutor(1) as pool:
        waiting=pool.submit(locker)
        try:
            assert await service.process_due_once(isolate_reads=True)==1
        finally:
            lock_now.set(); claim_started.set()
        waiting.result(timeout=4)
    (trace,) = _samples(caplog.records)
    assert trace['elapsed_us']['claim_sql']>=70_000
    assert trace['elapsed_us']['outer_commit_to_claim']>=trace['elapsed_us']['claim_sql']
    assert await service.process_due_once(isolate_reads=True)==0
    assert len(_samples(caplog.records))==1
    assert len(calls)==1 and calls[0][:2]==(CHANNEL,20) and calls[0][3] is True
    assert __import__('re').fullmatch(r'lock-test · #[0-9]+', calls[0][2])
    with pg.scope() as s:
        row=s.get(PublicationDelivery,row_id)
        assert (row.status,row.attempts)==('SENT',1)


def test_scope_and_rollback_cannot_consume_one_shot(pg):
    rec_id,_ = _seed(pg, status='SENT')
    service=PublicationOutboxService(StubRepo(),Notifier(),pickup_trace_lab_channel=CHANNEL)
    probe=service._pickup_trace
    with pg.scope() as s:
        service.enqueue_operation(s,rec_id,[CHANNEL],'REPLY','manual',{'text':'not natural'})
        service.enqueue_operation(s,rec_id,[CHANNEL-1],'REPLY','event:200',{'text':'not lab'},measure_pickup=True)
        service.enqueue_operation(s,rec_id,[CHANNEL],'UPDATE','event:201',{},measure_pickup=True)
    assert probe.row_id is None
    with pg.scope() as s:
        nested=s.begin_nested()
        service.enqueue_operation(s,rec_id,[CHANNEL],'REPLY','event:202',{'text':'nested rollback'},measure_pickup=True)
        nested.rollback()
    assert probe.row_id is None
    with pg.scope() as s:
        with s.begin_nested():
            first=service.enqueue_operation(s,rec_id,[CHANNEL],'REPLY','event:203',{'text':'first'},measure_pickup=True)[0].id
        service.enqueue_operation(s,rec_id,[CHANNEL],'REPLY','event:204',{'text':'second'},measure_pickup=True)
        assert probe.row_id is None
    assert probe.row_id == first


@pytest.mark.asyncio
@pytest.mark.parametrize('sink_fails', [False, True])
async def test_probe_has_identical_sql_and_notice_effects(pg, caplog, monkeypatch, sink_fails):
    from sqlalchemy import event
    from capitalguard.application.services import publication_outbox_service as module

    caplog.set_level(logging.INFO)
    original_info=module.logger.info
    if sink_fails:
        def reject_probe(message, *args, **kwargs):
            if message == 'PublicationPickupTrace %s':
                raise RuntimeError('SYNTHETIC_VALUE_MUST_NOT_APPEAR')
            original_info(message, *args, **kwargs)
        monkeypatch.setattr(module.logger, 'info', reject_probe)
    statements=[]
    def before(_conn,_cursor,statement,_parameters,_context,_executemany):
        statements.append(statement)

    rec_id,create_id=_seed(pg,status='SENT')
    with pg.scope() as s:
        s.add(PublishedMessage(recommendation_id=rec_id,telegram_channel_id=CHANNEL,telegram_message_id=20))
        s.get(PublicationDelivery,create_id).telegram_message_id=20

    async def run(channel, event_key):
        notifier=Notifier()
        calls=[]
        async def reply(destination,anchor,text,*,require_reply):
            calls.append((destination,anchor,text,require_reply))
            return 41
        notifier.post_notification_reply=reply
        service=PublicationOutboxService(StubRepo(),notifier,pickup_trace_lab_channel=channel)
        statements.clear()
        event.listen(pg.engine,'before_cursor_execute',before)
        try:
            with pg.scope() as s:
                service.enqueue_operation(s,rec_id,[CHANNEL],'REPLY',event_key,{'text':'exact'},measure_pickup=True)
            assert await service.process_due_once(isolate_reads=True)==1
        finally:
            event.remove(pg.engine,'before_cursor_execute',before)
        return statements.copy(),calls

    # Warm-up: the first reply allocates the channel display sequence (#1);
    # after that steady state the probe must add no SQL of its own.
    await run(None, 'event:204')
    off, off_calls=await run(None, 'event:205')
    assert not _samples(caplog.records)
    on, on_calls=await run(CHANNEL, 'event:206')
    assert len(_samples(caplog.records))==(0 if sink_fails else 1)
    if sink_fails:
        assert 'publication_outbox:pickup_trace_sink: RuntimeError' in caplog.text
        assert 'SYNTHETIC_VALUE_MUST_NOT_APPEAR' not in caplog.text
    assert off and on==off
    # Each reply carries the recommendation's channel display sequence
    # (allocated per recommendation in this shared PG database): the same
    # recommendation keeps the same number across off and on.
    import re as _re
    off_n=int(_re.fullmatch(r'exact · #([0-9]+)', off_calls[0][2]).group(1))
    on_n=int(_re.fullmatch(r'exact · #([0-9]+)', on_calls[0][2]).group(1))
    assert len(off_calls)==len(on_calls)==1
    assert off_calls==on_calls and off_calls[0][:2]==(CHANNEL,20) and off_calls[0][3] is True and on_n==off_n
    from capitalguard.infrastructure.db.models.recommendation_channel_ref import RecommendationChannelRef
    with pg.scope() as s:
        stored=s.query(RecommendationChannelRef).filter_by(recommendation_id=rec_id).one()
        assert stored.channel_sequence==off_n
