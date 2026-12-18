import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.infrastructure.db.repository import RecommendationRepository
from tests.test_publication_outbox import _recommendation


@pytest.mark.asyncio
async def test_committed_insert_wakes_idle_worker_and_duplicate_does_not(db_session, monkeypatch):
    service=PublicationOutboxService(RecommendationRepository(),Mock())
    rec=_recommendation(db_session); db_session.commit()
    scanned=asyncio.Event()
    scans=[]
    async def collect(**kw):
        scans.append(len(scans)); scanned.set(); return 0
    monkeypatch.setattr(service,'process_due_once',collect)
    await service.start(interval_seconds=60)
    try:
        await asyncio.wait_for(scanned.wait(),0.5); scanned.clear()
        service.enqueue_create_deliveries(db_session,rec.id,[-1007001])
        await asyncio.sleep(0)
        assert scans==[0]  # flush is not a commit
        db_session.commit()
        await asyncio.wait_for(scanned.wait(),0.5); scanned.clear()
        service.enqueue_create_deliveries(db_session,rec.id,[-1007001]); db_session.commit()
        await asyncio.sleep(0)
        assert scans==[0,1]
    finally:
        await asyncio.wait_for(service.stop(),0.5)


@pytest.mark.asyncio
async def test_savepoint_rollback_does_not_signal_and_commit_waits_for_root(db_session, monkeypatch):
    service=PublicationOutboxService(RecommendationRepository(),Mock()); rec=_recommendation(db_session); db_session.commit()
    signal=Mock(); monkeypatch.setattr(service,'_notify_committed_insert',signal)
    with db_session.begin():
        child=db_session.begin_nested(); service.enqueue_create_deliveries(db_session,rec.id,[-1007002]); child.rollback()
    signal.assert_not_called()
    with db_session.begin():
        with db_session.begin_nested(): service.enqueue_create_deliveries(db_session,rec.id,[-1007003])
        signal.assert_not_called()
    signal.assert_called_once_with()


@pytest.mark.asyncio
async def test_three_lifecycle_notices_remain_serial_and_restart_scans_pending_work(monkeypatch):
    service=PublicationOutboxService(Mock(),Mock())
    done=[]; active=0; found=asyncio.Event()
    monkeypatch.setattr(service,'_collect_due_work',lambda _: [(i,7) for i in range(1,4) if i not in done]);
    monkeypatch.setattr(service,'_load_delivery_entity',lambda _:SimpleNamespace(id=7))
    async def send(delivery,_):
        nonlocal active
        active+=1; assert active==1
        await asyncio.sleep(0)
        done.append(delivery); active-=1
        if len(done)==3: found.set()
    monkeypatch.setattr(service,'_deliver_one',send)
    await service.start(interval_seconds=60)
    await asyncio.wait_for(found.wait(),0.5); await asyncio.wait_for(service.stop(),0.5)
    assert done==[1,2,3]
    # Restart does not need a new insertion signal, and terminal rows never re-enter work.
    await service.start(interval_seconds=60); await asyncio.sleep(0.025); await asyncio.wait_for(service.stop(),0.5)
    assert done==[1,2,3]


@pytest.mark.asyncio
async def test_commit_during_active_scan_is_not_lost(db_session, monkeypatch):
    service = PublicationOutboxService(RecommendationRepository(), Mock())
    rec = _recommendation(db_session)
    db_session.commit()
    scanning, resume, rescanned = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def collect(**kwargs):
        if not scanning.is_set():
            scanning.set()
            await resume.wait()
        else:
            rescanned.set()
        return 0

    monkeypatch.setattr(service, 'process_due_once', collect)
    await service.start(interval_seconds=60)
    try:
        await asyncio.wait_for(scanning.wait(), 0.5)
        service.enqueue_create_deliveries(db_session, rec.id, [-1007004])
        db_session.commit()
        await asyncio.sleep(0)  # deliver signal to the loop while the original scan is held
        resume.set()
        await asyncio.wait_for(rescanned.wait(), 0.5)
    finally:
        resume.set()
        await asyncio.wait_for(service.stop(), 0.5)


@pytest.mark.asyncio
async def test_startup_continues_one_full_due_batch_without_a_fresh_signal(monkeypatch):
    service = PublicationOutboxService(Mock(), Mock())
    due = list(range(1, 27))
    delivered = []
    done = asyncio.Event()
    active = 0
    scans = []

    def collect(limit):
        scans.append(limit)
        return [(row, 7) for row in due[:limit]]

    async def send(delivery, _):
        nonlocal active
        active += 1
        assert active == 1
        await asyncio.sleep(0)
        due.remove(delivery)
        delivered.append(delivery)
        active -= 1
        if not due:
            done.set()

    monkeypatch.setattr(service, '_collect_due_work', collect)
    monkeypatch.setattr(service, '_load_delivery_entity', lambda _: SimpleNamespace(id=7))
    monkeypatch.setattr(service, '_deliver_one', send)
    await service.start(interval_seconds=60)
    try:
        await asyncio.wait_for(done.wait(), 0.5)
        assert delivered == list(range(1, 27))
        assert scans == [25, 25]
    finally:
        await asyncio.wait_for(service.stop(), 0.5)


@pytest.mark.asyncio
async def test_saturated_worker_continuation_is_bounded_per_wake(monkeypatch):
    service = PublicationOutboxService(Mock(), Mock())
    first_wake_drained = asyncio.Event()
    second_wake_drained = asyncio.Event()
    scans = []

    async def saturated(**kwargs):
        scans.append(kwargs)
        if len(scans) == 2:
            first_wake_drained.set()
        if len(scans) == 4:
            second_wake_drained.set()
        return 25  # No change to eligibility: a durable predecessor could still be pending.

    monkeypatch.setattr(service, 'process_due_once', saturated)
    await service.start(interval_seconds=60)
    try:
        await asyncio.wait_for(first_wake_drained.wait(), 0.5)
        await asyncio.sleep(0)
        assert len(scans) == 2
        service._notify_committed_insert()
        await asyncio.wait_for(second_wake_drained.wait(), 0.5)
        await asyncio.sleep(0)
        assert len(scans) == 4
    finally:
        await asyncio.wait_for(service.stop(), 0.5)
