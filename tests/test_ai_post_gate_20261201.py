import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0,str(Path(__file__).parents[1]/'ai_service'))
from services.provider_gate import PostGate, next_pacific_midnight


def test_paused_boot_and_shared_counted_slots():
    now=[0.0]
    utc=datetime(2026,12,1,tzinfo=timezone.utc)
    async def sleep(n):now[0]+=n
    g=PostGate(clock=lambda:now[0],sleep=sleep,utcnow=lambda:utc)
    assert not asyncio.run(g.acquire_slot())
    g.approve_budget(3,utc+timedelta(hours=1))
    async def run():
        starts=[]
        for _ in range(3):
            async with g.lock():
                assert await g.acquire_slot()
                starts.append(now[0])
        return starts
    assert asyncio.run(run())==[0,8,16]
    assert g.admitted==3 and not asyncio.run(g.acquire_slot())


def test_unknown_escalation_retry_after_and_no_reduced_cooldown():
    g=PostGate(clock=lambda:0)
    g.approve_budget(10,datetime.now(timezone.utc)+timedelta(hours=1))
    for expected in (60,120,300,900,3600):
        g.pause()
        assert g.retry_after()==expected
    g.pause(9000)
    g.pause(1,cause='minute')
    assert g.retry_after()==9000


def test_pacific_midnight_dst_and_daily_budget_not_auto_reset():
    # Spring/fall transition dates produce 23/25-hour local calendar days.
    for day,hours in ((datetime(2026,3,8,8,tzinfo=timezone.utc),23),(datetime(2026,11,1,7,tzinfo=timezone.utc),25)):
        assert (next_pacific_midnight(day)-day).total_seconds()==hours*3600
    g=PostGate()
    g.approve_budget(10,datetime.now(timezone.utc)+timedelta(days=1))
    g.pause(cause='daily')
    assert g.remaining==0


def test_cancelled_wait_does_not_reserve_or_debit():
    async def run():
        waiting=asyncio.Event()
        async def sleep(_):
            waiting.set()
            await asyncio.Event().wait()
        g=PostGate(clock=lambda:0,sleep=sleep)
        g.approve_budget(2,datetime.now(timezone.utc)+timedelta(days=1))
        assert await g.acquire_slot()
        task=asyncio.create_task(g.acquire_slot())
        await waiting.wait()
        task.cancel()
        try:await task
        except asyncio.CancelledError:pass
        assert g.remaining==1 and g.admitted==1 and g.next_at==8
    asyncio.run(run())


def test_shared_post_helper_all_admitted_requests_count_and_429_stops_retry(monkeypatch):
    from services import parsing_utils as U
    utc=datetime.now(timezone.utc)
    now=[0.0]
    async def sleep(n):now[0]+=n
    g=PostGate(clock=lambda:now[0],sleep=sleep)
    g.approve_budget(4,utc+timedelta(days=1))
    monkeypatch.setattr(U,'POST_GATE',g)
    monkeypatch.setenv('AI_ROUTE_MAX_ATTEMPTS','3')
    calls=[]
    class Response:
        status_code=429
        text='not inspected'
        headers={'Retry-After':'200'}
        def json(self):return {}
    class Client:
        async def __aenter__(self):return self
        async def __aexit__(self,*a):pass
        async def post(self,*a,**kw):calls.append(kw);return Response()
    monkeypatch.setattr(U.httpx,'AsyncClient',Client)
    async def run():
        with U.routed_call():
            first=await U._post_with_retries('https://invalid.test',{}, {})
            second=await U._post_with_retries('https://invalid.test',{}, {})
        return first,second
    first,second=asyncio.run(run())
    assert first[2]==second[2]==429 and len(calls)==1
    assert g.admitted==1 and g.remaining==3 and g.retry_after()==200


def test_concurrent_shared_gate_and_cancelled_lock_wait_release():
    async def run():
        clock=[0.0]
        async def sleep(n):clock[0]+=n;await asyncio.sleep(0)
        g=PostGate(clock=lambda:clock[0],sleep=sleep)
        g.approve_budget(4,datetime.now(timezone.utc)+timedelta(days=1))
        starts=[]
        async def one():
            async with g.slot() as ok:
                assert ok
                starts.append(clock[0])
        await asyncio.gather(one(),one(),one())
        assert starts==[0,8,16]
        await g.lock().acquire()
        task=asyncio.create_task(one())
        await asyncio.sleep(0)
        task.cancel()
        try:await task
        except asyncio.CancelledError:pass
        assert g.remaining==1
        g.lock().release()
    asyncio.run(run())


def test_provider_gate_wait_timeout_is_bounded_and_releases(monkeypatch):
    import services.provider_gate as P
    async def run():
        g=PostGate()
        await g.lock().acquire()
        original=P.asyncio.wait_for
        limits=[]
        async def fast(awaitable, timeout):
            limits.append(timeout)
            return await original(awaitable,timeout=0.001)
        monkeypatch.setattr(P.asyncio,'wait_for',fast)
        async with g.slot() as admitted:
            assert not admitted
        assert limits==[10] and g.admitted==0
        assert g.lock().locked()
        g.lock().release()
    asyncio.run(run())


def test_service_cooldown_reaches_read_endpoint_and_preserves_input_validation(monkeypatch):
    import main
    from services import single_truth_reader as R
    from fastapi import HTTPException
    import pytest
    g=PostGate(clock=lambda:0)
    g.approve_budget(10,datetime.now(timezone.utc)+timedelta(hours=1))
    g.pause(321)
    monkeypatch.setattr(main,'POST_GATE',g)
    monkeypatch.setenv('SINGLE_TRUTH_READER_ENABLED','1')
    async def read(*a):return {'status':'provider_error'}
    monkeypatch.setattr(R,'read_once',read)
    class Req:
        async def json(self):return {'text':'dummy'}
    with pytest.raises(HTTPException) as e:asyncio.run(main.read_signal(Req()))
    assert e.value.status_code==503 and e.value.headers['Retry-After']=='321'
