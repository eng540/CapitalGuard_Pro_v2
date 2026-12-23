"""Hard pause and fallback exclusion. Offline, fake credentials and transports only."""
import asyncio
import sys
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).parents[1] / 'ai_service'))
from services import single_truth_reader as R, llm_parser as L, image_parser as I
from services.provider_router import ProviderRouter


def forbidden(*args, **kwargs):
    raise AssertionError('network or route construction is forbidden')


@pytest.mark.parametrize('reader,router', [('0','0'), ('0','1'), ('1','0')])
def test_reader_requires_two_flags(monkeypatch, reader, router):
    monkeypatch.setenv('SINGLE_TRUTH_READER_ENABLED', reader)
    monkeypatch.setenv('AI_ROUTER_ENABLED', router)
    monkeypatch.setattr(R, 'get_provider_router', forbidden)
    assert asyncio.run(R.read_once('dummy')) == {'status':'provider_error','error_code':'provider_unavailable','provider_usage':{'provider_calls': 0, 'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0, 'cost': 0.0, 'currency': None, 'usage_complete': True, 'cost_complete': True, 'unavailable_reason': None}}


@pytest.mark.parametrize('module,entry,arg', [(L,'parse_with_llm','dummy'),(I,'parse_with_vision','https://invalid.test/image')])
def test_router_off_blocks_legacy_and_download(monkeypatch,module,entry,arg):
    monkeypatch.setenv('AI_ROUTER_ENABLED','0')
    for key in ('LLM_API_KEY','LLM_API_URL','LLM_MODEL'):
        monkeypatch.setattr(module,key,'fake-legacy-value')
    monkeypatch.setattr(module,'_post_with_retries',forbidden)
    monkeypatch.setattr(module,'get_provider_router',forbidden)
    if module is I:monkeypatch.setattr(I.httpx,'AsyncClient',forbidden)
    expected = {'__error_code__':'provider_unavailable'}
    if module is L:
        expected['__provider_usage__'] = {'provider_calls': 0, 'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0, 'cost': 0.0, 'currency': None, 'usage_complete': True, 'cost_complete': True, 'unavailable_reason': None}
    assert asyncio.run(getattr(module,entry)(arg)) == expected


@pytest.mark.parametrize('value',['[]','invalid-json'])
def test_explicit_route_config_never_uses_legacy(monkeypatch,value):
    monkeypatch.setenv('AI_MODEL_ROUTES',value)
    import services.provider_router as P
    monkeypatch.setattr(P,'_legacy_routes_from_env',forbidden)
    assert not ProviderRouter.from_env().routes


def test_router_on_empty_vision_no_download(monkeypatch):
    monkeypatch.setenv('AI_ROUTER_ENABLED','1')
    monkeypatch.setattr(I,'get_provider_router',lambda:ProviderRouter([]))
    monkeypatch.setattr(I.httpx,'AsyncClient',forbidden)
    assert asyncio.run(I.parse_with_vision('https://invalid.test/image')) == {'__error_code__':'provider_unavailable'}


def test_router_vision_failure_excludes_populated_legacy_fallback(monkeypatch):
    import json
    from services.provider_router import ProviderRoute
    monkeypatch.setenv('AI_ROUTER_ENABLED','1')
    monkeypatch.setattr(I,'LLM_PROVIDER','openrouter')
    monkeypatch.setattr(I,'GOOGLE_API_KEY','fake-legacy-google')
    route=ProviderRoute('gemini','gemini-2.5-flash-lite','https://generativelanguage.googleapis.com/v1beta/openai/chat/completions','fake-free', 'openai',frozenset({'vision'}),1)
    router=ProviderRouter([route])
    monkeypatch.setattr(I,'get_provider_router',lambda:router)
    class Response:
        content=b'image'
        headers={'content-type':'image/png'}
        def raise_for_status(self): pass
    class Client:
        async def __aenter__(self):return self
        async def __aexit__(self,*a):pass
        async def get(self,*a,**kw):return Response()
    monkeypatch.setattr(I.httpx,'AsyncClient',Client)
    seen=[]
    async def post(url,headers,payload):
        seen.append(url)
        return False,None,503,'',None, None
    monkeypatch.setattr(I,'_post_with_retries',post)
    out=asyncio.run(I.parse_with_vision('https://invalid.test/image'))
    assert out == {'__error_code__':'provider_unavailable'}
    assert seen == [route.api_url]


def test_both_on_reader_one_mocked_call(monkeypatch):
    import json
    from services.provider_router import ProviderRoute
    monkeypatch.setenv('SINGLE_TRUTH_READER_ENABLED','1')
    monkeypatch.setenv('AI_ROUTER_ENABLED','1')
    route=ProviderRoute('gemini','m','https://invalid.test/chat','fake', 'openai',frozenset({'text'}),1)
    monkeypatch.setattr(R,'get_provider_router',lambda:ProviderRouter([route]))
    calls=[]
    async def post(*a):
        calls.append(a)
        return True,{'choices':[{'message':{'content':'{"message_kind":"NOT_SIGNAL"}'}}]},200,'',None, None
    monkeypatch.setattr(R,'_post_with_retries',post)
    assert asyncio.run(R.read_once('dummy'))['status']=='ok'
    assert len(calls)==1


def test_endpoint_reader_off_router_on_no_network(monkeypatch):
    import main
    from fastapi import HTTPException
    monkeypatch.setenv('SINGLE_TRUTH_READER_ENABLED','0')
    monkeypatch.setenv('AI_ROUTER_ENABLED','1')
    monkeypatch.setattr(R,'read_once',forbidden)
    with pytest.raises(HTTPException) as e:
        asyncio.run(main.read_signal(None))
    assert e.value.status_code==404


def test_no_route_config_requires_explicit_legacy_optin(monkeypatch):
    import services.provider_router as P
    monkeypatch.delenv('AI_MODEL_ROUTES',raising=False)
    monkeypatch.delenv('AI_LEGACY_ROUTES_ENABLED',raising=False)
    calls=[]
    monkeypatch.setattr(P,'_legacy_routes_from_env',lambda:calls.append(1) or [])
    assert not P.ProviderRouter.from_env().routes and calls==[]
    monkeypatch.setenv('AI_LEGACY_ROUTES_ENABLED','1')
    P.ProviderRouter.from_env()
    assert calls==[1]


def test_vision_selects_first_route_once_with_interval(monkeypatch):
    import tests.test_ai_vision_content_verdict as V
    calls=V._setup(monkeypatch,[V.GOOD,V.GOOD])
    router=I.get_provider_router()
    router.min_interval_seconds=30
    selections=[]
    select=router.routes_for
    def once(cap):
        selections.append(cap)
        return select(cap)
    monkeypatch.setattr(router,'routes_for',once)
    assert V._run()['asset']=='ETHUSDT'
    assert calls==[0] and selections==['vision']
