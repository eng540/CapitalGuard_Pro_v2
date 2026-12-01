import asyncio
from datetime import datetime,timedelta,timezone
from types import SimpleNamespace
import pytest
from capitalguard.application.services.retry_delay import retry_seconds
from capitalguard.application.services import historical_ai_routing as R,ai_retry_queue as Q


def test_retry_header_formats_no_nan_or_negative():
    assert retry_seconds('9999')==9999
    assert retry_seconds('-1')==0
    assert retry_seconds('nan') is None
    assert retry_seconds('infinity') is None
    assert retry_seconds('bad') is None
    assert retry_seconds('Tue, 01 Dec 2099 12:00:00 GMT')>3600


def test_large_image_retry_after_prevents_immediate_second_call():
    calls=[]
    async def call():
        calls.append(1)
        return {'status':'error','error_code':'provider_unavailable','retry_after':7200,'no_signal_routes':2}
    out=asyncio.run(R.route_image(call,deadline_seconds=60))
    assert len(calls)==1 and out.retry_after==7200 and out.no_signal_routes==2


def test_text_http_header_becomes_safe_error_field(monkeypatch):
    import httpx
    async def handle(req):return httpx.Response(503,headers={'Retry-After':'9000'},json={'private':'NOTPROPAGATED'})
    client=httpx.AsyncClient(transport=httpx.MockTransport(handle))
    class C:
        async def __aenter__(self):return client
        async def __aexit__(self,*a):await client.aclose()
    monkeypatch.setattr(httpx,'AsyncClient',lambda:C())
    with pytest.raises(R.AiProviderError) as e:asyncio.run(R.make_http_ai_call('https://invalid.test',1)('dummy'))
    assert e.value.retry_after==9000 and 'NOTPROPAGATED' not in str(e.value)


def test_enqueue_and_reschedule_max_server_delay(db_session):
    t=datetime(2026,12,1,tzinfo=timezone.utc)
    j=Q.enqueue(db_session,update_id=777002,chat_id=1,telegram_user_id=2,update_json={'x':1},now=t,retry_after=9000)
    assert j.next_attempt_at==t+timedelta(seconds=9000)
    j.attempts=2
    db_session.flush()
    Q.reschedule(db_session,j.id,'provider',now=t,retry_after=8000)
    db_session.expire_all()
    got=db_session.get(type(j),j.id).next_attempt_at
    assert got.replace(tzinfo=timezone.utc)==t+timedelta(seconds=8000)


def test_retry_state_accumulates_delay_without_new_enqueue(monkeypatch):
    from capitalguard.interfaces.telegram import historical_ai_retry as H
    state={}
    token=H.RETRY_STATE.set(state)
    try:
        asyncio.run(H.defer_provider_failure(None,None,'AI_PROVIDER_UNAVAILABLE',retry_after=500))
        asyncio.run(H.defer_provider_failure(None,None,'AI_PROVIDER_UNAVAILABLE',retry_after=1))
        assert state['retry_after']==500 and state['defer']
    finally:H.RETRY_STATE.reset(token)


def test_image_proxy_preserves_retry_header_without_provider_body(monkeypatch):
    from capitalguard.application.services import image_parsing_service as P
    import httpx
    service=P.ImageParsingService()
    original=service.http_client
    asyncio.run(original.aclose())
    service.parse_image_url='https://invalid.test/parse_image'
    async def file(_):return 'https://invalid.test/photo'
    service._get_telegram_file_url=file
    class Client:
        async def post(self,*a,**kw):return httpx.Response(503,headers={'Retry-After':'9000'},json={'private':'DONOTSEND'})
    service.http_client=Client()
    out=asyncio.run(service.parse_image_from_file_id(1,'fake'))
    assert out['retry_after']==9000 and out['error_code']=='provider_unavailable'
    assert 'DONOTSEND' not in str(out)
