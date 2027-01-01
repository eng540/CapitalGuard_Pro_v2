"""Private ASGI proof only, no application startup or network."""
from tests.reviewed_creation_fixture import persist_reviewed_fixture
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from capitalguard.infrastructure.market.card_quotes import CardObservedQuote, StreamCardQuotes
from capitalguard.interfaces.api.routers import webapp
from tests.test_reconcile_independent_session import registry  # noqa: F401

router = webapp.router


@pytest.fixture
def app():
    isolated = FastAPI()
    isolated.include_router(router)
    isolated.state.services = {}
    return isolated


@pytest.mark.asyncio
async def test_optional_form_endpoint_does_not_change_legacy_price_response(monkeypatch, app):
    now = datetime.now(timezone.utc)
    observation = now - timedelta(seconds=2)
    quotes = StreamCardQuotes()
    quotes.observe('Spot', {'symbol':'BTCUSDT', 'price':'104', 'replay':False,
                            'venue_ts':int(observation.timestamp()*1000)})
    lookup = AsyncMock(return_value=88.0)
    monkeypatch.setattr(app.state, 'services', {'price_service': SimpleNamespace(get_cached_price=lookup),
                                                'alert_service':SimpleNamespace(observed_card_quote=quotes.get)})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://synthetic.invalid') as client:
        assert (await client.get('/api/webapp/price?symbol=BTCUSDT')).json() == {'price': 88.0}
        no_quote = await client.get('/api/webapp/price?quote_scope=venue&symbol=BTCUSDT&market=Futures')
        assert no_quote.json() == {'symbol':'BTCUSDT', 'market':'Futures', 'source':'venue_only',
                                  'status':'unavailable', 'price':None, 'remaining_ms':0,'observed_at':None}
        spot = await client.get('/api/webapp/price?quote_scope=venue&symbol=BTCUSDT&market=Spot')
        data = spot.json()
        assert data['price'] == 104 and data['status'] == 'available' and data['source'] == 'venue_only'
        assert 0 < data['remaining_ms'] <= 8000 and spot.headers['cache-control'] == 'no-store'
        event = datetime.fromtimestamp(int(observation.timestamp()*1000)/1000,timezone.utc)
        assert datetime.fromisoformat(data['observed_at']) == event
        bad_market = await client.get('/api/webapp/price?quote_scope=venue&symbol=BTCUSDT&market=Unknown')
        no_market = await client.get('/api/webapp/price?quote_scope=venue&symbol=BTCUSDT')
        assert bad_market.status_code == no_market.status_code == 422
    lookup.assert_awaited_once_with('BTCUSDT','Futures',False)


@pytest.mark.asyncio
@pytest.mark.parametrize('only_venue,mkt,expected_rest,expected_aggregate', [
    (False, 'Futures', 1, 1), (True, 'Futures', 1, 0), (True, 'Spot', 1, 0),
])
async def test_real_price_service_does_not_add_retry_loop_during_sequential_outage(
        monkeypatch, app, only_venue, mkt, expected_rest, expected_aggregate):
    from capitalguard.application.services import price_service as prices

    monkeypatch.setenv('MARKET_DATA_PROVIDER','binance')
    monkeypatch.setattr(prices, 'price_cache', prices.InMemoryCache(ttl_seconds=10))
    monkeypatch.setattr('capitalguard.infrastructure.price_cache.core_cache', SimpleNamespace(get=AsyncMock(return_value=None)))
    rest = AsyncMock(return_value=None)
    timed_rest = AsyncMock(return_value=None)
    monkeypatch.setattr(prices.BinancePricing, 'get_timed_futures_price', timed_rest)
    display = AsyncMock(return_value=None)
    spot_print = AsyncMock(return_value=None)
    monkeypatch.setattr(prices.BinancePricing, 'get_timed_spot_price', spot_print)
    monkeypatch.setattr(prices.BinancePricing, 'get_spot_display_price', display)
    aggregate = AsyncMock(return_value=88.0)
    monkeypatch.setattr(prices.BinancePricing, 'get_price', rest)
    monkeypatch.setattr(prices, 'CoinGeckoClient', lambda: SimpleNamespace(get_price=aggregate))
    monkeypatch.setattr(app.state, 'services', {'price_service':prices.PriceService()})
    url = '/api/webapp/price?symbol=BTCUSDT' + (f'&market={mkt}&quote_scope=venue' if only_venue else '')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://synthetic.invalid') as client:
        for _ in range(6):
            response = await client.get(url)
            assert response.status_code == 200
            assert response.json()['price'] == (None if only_venue else 88.0)
    assert rest.await_count + timed_rest.await_count + display.await_count == expected_rest and aggregate.await_count == expected_aggregate
    assert spot_print.await_count == int(only_venue and mkt=='Spot')
    if not only_venue:
        rest.assert_awaited_once_with('BTCUSDT', False)
    if only_venue and mkt == 'Futures':
        timed_rest.assert_awaited_once_with('BTCUSDT')
    if only_venue and mkt == 'Spot':
        display.assert_awaited_once_with('BTCUSDT')


@pytest.mark.asyncio
async def test_timed_coverage_and_expiry_use_venue_timestamp_not_read_time(monkeypatch, app):
    from capitalguard.infrastructure.market import card_quotes
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    clock = [base]
    class ClockMeta(type):
        def __instancecheck__(cls, instance):
            return isinstance(instance, datetime)
    class Clock(datetime, metaclass=ClockMeta):
        @classmethod
        def now(cls, tz=None):
            return clock[0]
    monkeypatch.setattr(card_quotes,'datetime',Clock)
    monkeypatch.setattr(webapp,'datetime',Clock)
    quotes = StreamCardQuotes()
    fresh = {'replay':False,'venue_ts':int(base.timestamp()*1000),'price':'104'}
    quotes.observe('Spot',{**fresh,'symbol':'BTCUSDT'})
    quotes.observe('Futures',{**fresh,'symbol':'ETHUSDT'})
    quotes.observe('Spot',{**fresh,'symbol':'ADAUSDT','replay':True})
    quotes.observe('Spot',{**fresh,'symbol':'XRPUSDT','venue_ts':None})
    scalar = AsyncMock(return_value=144.0)
    app.state.services={'price_service': SimpleNamespace(get_cached_price=scalar),
                        'alert_service':SimpleNamespace(observed_card_quote=quotes.get)}
    def url(s, m):
        return f'/api/webapp/price?quote_scope=venue&symbol={s}&market={m}'
    clock[0] += timedelta(seconds=9)
    pairs = [('BTCUSDT','Spot'),('BTCUSDT','Futures'),('ETHUSDT','Futures'),
             ('ADAUSDT','Spot'),('XRPUSDT','Spot'),('SOLUSDT','Spot')]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://synthetic.invalid') as client:
        results = [(await client.get(url(*pair))).json() for pair in pairs]
        assert [i for i,q in enumerate(results) if q['status']=='available'] == [0,2]
        assert results[0]['remaining_ms']==1000 and results[0]['observed_at']==base.isoformat()
        clock[0] += timedelta(seconds=1)
        now_expired=(await client.get(url(*pairs[0]))).json()
        assert now_expired['price'] is None and now_expired['status']=='unavailable'
        app.state.services['alert_service'].observed_card_quote = lambda *_: CardObservedQuote(
            'BTCUSDT','Spot','BINANCE_REST',Decimal(100),Clock.now())
        assert (await client.get(url(*pairs[0]))).json()['price'] is None
    scalar.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('patch', [
    {'time':None}, {'time':True}, {'time':'1767225600000'}, {'time':0},
    {'time':1767225600000000}, {'symbol':'SOLUSDT'}, {'price':'NaN'}, {'price':'0'},
])
async def test_existing_futures_wire_rejects_unbound_timestamps(monkeypatch, patch):
    from capitalguard.infrastructure.pricing import binance
    get = AsyncMock(return_value=httpx.Response(200,json={'symbol':'BTCUSDT','price':'104','time':1767225600000, **patch}))
    monkeypatch.setattr(binance.BinancePricing,'_get_client',lambda:SimpleNamespace(get=get))
    assert await binance.BinancePricing.get_timed_futures_price('BTCUSDT') is None
    get.assert_awaited_once_with(binance.BINANCE_FUT_TICKER,params={'symbol':'BTCUSDT'},timeout=4.0)


@pytest.mark.asyncio
async def test_futures_rest_supports_unwatched_symbol_without_rebasing_age_or_spot_fallback(monkeypatch, app):
    from capitalguard.application.services import price_service as prices
    from capitalguard.infrastructure.pricing import binance
    from capitalguard.infrastructure.market import card_quotes
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    clock = [base + timedelta(seconds=8)]
    class ClockMeta(type):
        def __instancecheck__(cls, instance):
            return isinstance(instance, datetime)
    class Clock(datetime, metaclass=ClockMeta):
        @classmethod
        def now(cls, tz=None):
            return clock[0]
    monkeypatch.setenv('MARKET_DATA_PROVIDER','binance')
    monkeypatch.setattr(webapp,'datetime',Clock)
    monkeypatch.setattr(card_quotes,'datetime',Clock)
    monkeypatch.setattr(prices,'datetime',Clock)
    monkeypatch.setattr(prices,'price_cache',prices.InMemoryCache(ttl_seconds=10))
    responses = {'BTCUSDT': {'symbol':'BTCUSDT','price':'104','time':int(base.timestamp()*1000)}}
    async def ticker(url, *, params, timeout):
        return httpx.Response(200,json=responses[params['symbol']])
    get = AsyncMock(side_effect=ticker)
    monkeypatch.setattr(binance.BinancePricing,'_get_client',lambda:SimpleNamespace(get=get))
    app.state.services={'price_service':prices.PriceService(), 'alert_service':SimpleNamespace(observed_card_quote=lambda *_:None)}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://synthetic.invalid') as client:
        futures='/api/webapp/price?quote_scope=venue&symbol=BTCUSDT&market=Futures'
        spot='/api/webapp/price?quote_scope=venue&symbol=BTCUSDT&market=Spot'
        first=(await client.get(futures)).json()
        assert first['price']==104 and first['remaining_ms']==2000 and first['observed_at']==base.isoformat()
        clock[0]+=timedelta(seconds=1)
        second=(await client.get(futures)).json()
        assert second['price']==104 and second['remaining_ms']==1000 and second['observed_at']==first['observed_at']
        clock[0]+=timedelta(seconds=1)
        assert (await client.get(futures)).json()['status']=='unavailable'
        # At venue expiry the cache dies with the timestamp and one bounded
        # re-fetch is attempted (2027-01-01 creation closure); it returns
        # the same stale print here, so the answer stays unavailable and
        # the age is never rebased.
        assert [c.args[0] for c in get.await_args_list] == [binance.BINANCE_FUT_TICKER, binance.BINANCE_FUT_TICKER]
        assert all(c.kwargs == {'params': {'symbol': 'BTCUSDT'}, 'timeout': 4.0} for c in get.await_args_list)
        assert (await client.get(spot)).json()['status']=='unavailable'
        assert [c.args[0] for c in get.await_args_list] == [binance.BINANCE_FUT_TICKER, binance.BINANCE_FUT_TICKER, binance.BINANCE_SPOT_AGGTRADE, binance.BINANCE_SPOT_TICKER]


@pytest.mark.asyncio
async def test_spot_only_display_preserves_receipt_clock_even_if_cached(monkeypatch, app):
    from capitalguard.application.services import price_service as prices
    from capitalguard.infrastructure.pricing import binance
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    clock = [base]
    class ClockMeta(type):
        def __instancecheck__(cls, instance):
            return isinstance(instance, datetime)
    class Clock(datetime, metaclass=ClockMeta):
        @classmethod
        def now(cls, tz=None):
            return clock[0]
    monkeypatch.setenv('MARKET_DATA_PROVIDER','binance')
    monkeypatch.setattr(webapp,'datetime',Clock)
    monkeypatch.setattr(binance,'datetime',Clock)
    monkeypatch.setattr(prices,'price_cache',prices.InMemoryCache(ttl_seconds=10))
    get = AsyncMock(return_value=httpx.Response(200,json={'symbol':'BTCUSDT','price':'104'}))
    monkeypatch.setattr(binance.BinancePricing,'_get_client',lambda:SimpleNamespace(get=get))
    app.state.services={'price_service':prices.PriceService()}
    url='/api/webapp/price?quote_scope=venue&symbol=BTCUSDT&market=Spot'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://synthetic.invalid') as client:
        first=(await client.get(url)).json()
        assert first['display_price']==104 and first['price'] is None and first['observed_at'] is None
        assert first['status']=='display_only' and first['clock_basis']=='local_receipt'
        assert first['received_at']==base.isoformat() and first['remaining_ms']==10000
        clock[0]+=timedelta(seconds=9)
        second=(await client.get(url)).json()
        assert second['remaining_ms']==1000 and second['received_at']==first['received_at']
        clock[0]+=timedelta(seconds=1)
        assert (await client.get(url)).json()['status']=='unavailable'
    from unittest.mock import call
    assert get.await_args_list == [call(binance.BINANCE_SPOT_AGGTRADE,params={'symbol':'BTCUSDT','limit':1},timeout=4.0),
                                   call(binance.BINANCE_SPOT_TICKER,params={'symbol':'BTCUSDT'},timeout=4.0)]


@pytest.mark.asyncio
@pytest.mark.parametrize('override', [{'time': None}, {'time': 'bad'}, {'time': 1000}, {'timestamp': 0},
                                     {'symbol': 'ETHUSDT'}, {'price': 'NaN'}, {'price': '0'}])
async def test_spot_rows_never_downgrade_claimed_timestamp_or_admit_invalid_prices(monkeypatch, override):
    from capitalguard.infrastructure.pricing import binance
    get = AsyncMock(return_value=httpx.Response(200,json={'symbol':'BTCUSDT','price':'104', **override}))
    monkeypatch.setattr(binance.BinancePricing,'_get_client',lambda:SimpleNamespace(get=get))
    assert await binance.BinancePricing.get_spot_display_price('BTCUSDT') is None




def _bind(monkeypatch):
    """The preview-binding secret for the endpoint under test (set, never read)."""
    monkeypatch.setattr(webapp.settings, "API_KEY", "test-preview-binding-key")


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['/api/webapp/create','/api/webapp/recommendations/confirm','/api/webapp/recommendations/preview'])
@pytest.mark.parametrize('case', ['fresh','missing','expired','wrong_pair','wrong_market','future','receipt','unauthenticated','numeric_spoof'])
async def test_existing_web_endpoints_require_signed_venue_and_reject_numeric_market_spoof(monkeypatch, app, registry, path, case):
    from contextlib import nullcontext
    from fastapi import HTTPException
    from unittest.mock import Mock
    from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent
    from capitalguard.infrastructure.pricing.binance import SpotReceiptQuote
    from tests.test_p1_unified_activation_20261206 import _service, _analyst
    session=registry()
    svc, announced = _service(monkeypatch)
    actor, channel = _analyst(session)
    now=datetime.now(timezone.utc)
    symbol='ETHUSDT' if case=='wrong_pair' else 'BTCUSDT'
    market='Futures' if case=='wrong_market' else 'Spot'
    stamp=now+timedelta(seconds={'expired':-15,'future':4}.get(case,-1))
    quote=CardObservedQuote(symbol,market,'BINANCE_WS',Decimal('104'),stamp)
    if case=='missing': quote=None
    if case=='receipt': quote=SpotReceiptQuote(symbol,Decimal('104'),stamp)
    svc.alert_service.observed_card_quote=Mock(return_value=quote)
    svc.price_service.get_cached_price=AsyncMock(return_value=199.0)
    svc.price_service.get_timed_spot_quote=AsyncMock(return_value=None)
    app.state.services={'creation_service':svc}
    identity=Mock(return_value=actor.telegram_user_id,side_effect=HTTPException(401) if case=='unauthenticated' else None)
    monkeypatch.setattr(webapp,'resolve_webapp_actor',identity)
    monkeypatch.setattr(webapp,'session_scope',lambda:nullcontext(session))
    _bind(monkeypatch)
    body=dict(asset='BTCUSDT',market='SPOT',side='LONG',order_type='MARKET',entry=0,
              stop_loss=95, targets_raw='115@100', idempotency_key='old-numeric-fixture-12345',
              reviewed_market_entry='104', market_slippage_pct='0.10', channel_ids=[channel.telegram_channel_id])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://synthetic.invalid') as client:
        if not path.endswith('/preview') and case != 'unauthenticated':
            svc.alert_service.observed_card_quote.return_value=CardObservedQuote('BTCUSDT','Spot','BINANCE_WS',Decimal('104'),now)
            start=(await client.post('/api/webapp/recommendations/preview',json=body)).json()
            assert start['ok']
            body['preview_token']=start['preview_token']
            svc.alert_service.observed_card_quote.return_value=quote
        if case=='numeric_spoof': body['entry']=99
        response=await client.post(path,json=body)
    if case=='fresh':
        assert response.json()['ok'] is True
        if path.endswith('/preview'):
            assert response.json()['preview']['entry']=='104' and session.query(Recommendation).count()==0
        else:
            assert session.query(Recommendation).one().entry==Decimal('104')
            assert session.query(RecommendationEvent).one().event_data['venue_observed_at']==stamp.isoformat()
        assert svc.alert_service.observed_card_quote.call_count == (1 if path.endswith('/preview') else 2)
    else:
        if case=='unauthenticated':
            assert response.status_code==401
        elif case=='numeric_spoof':
            assert response.json()['ok'] is False
        else:
            assert response.json()['ok'] is False
            assert response.json()['error']['code'] in ('VALIDATION_ERROR','MARKET_REVIEW_CHANGED','COMMAND_REJECTED')
        assert session.query(Recommendation).count()==0
    svc.price_service.get_cached_price.assert_not_awaited()
    announced.assert_not_awaited()
    session.rollback()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['fresh','elapsed_after_validation','spoofed_entry','wrong_market','bad_targets'])
async def test_actual_creator_uses_timed_quote_or_never_allocates(monkeypatch,case):
    from capitalguard.application.services import creation_service as core
    from capitalguard.application.services.web_venue_quote import remaining_web_venue_ms as remaining
    from tests.test_telegram_market_origin_20261215 import harness, event_data
    fixture=harness(monkeypatch, [999.0])
    quote=CardObservedQuote('BTCUSDT','Futures' if case=='wrong_market' else 'Spot', 'BINANCE_WS',
                            Decimal('104'),datetime.now(timezone.utc)-timedelta(seconds=1))
    if case=='elapsed_after_validation':
        values=iter([1000,0])
        monkeypatch.setattr(core,'remaining_web_venue_ms',lambda *args: remaining(*args) and next(values))
    rec_args=dict(asset='BTCUSDT',market='Spot',side='LONG', order_type='MARKET',
                  entry=Decimal('98') if case=='spoofed_entry' else Decimal('0'), stop_loss=Decimal('95'),
                  targets=[{'price':Decimal('102' if case=='bad_targets' else '115'), 'close_percent':100}])
    from capitalguard.config import settings
    from capitalguard.domain.preview_binding import issue_preview_token, recommendation_content_hash
    monkeypatch.setattr(settings, 'API_KEY', 'writer-signed-fixture')
    rec_args['market_slippage_pct']='0.10'
    token=issue_preview_token(settings.API_KEY, fixture.actor.id, recommendation_content_hash(rec_args, '104'),
        market_observation={'source':quote.source,'observed_at':quote.observed_at.isoformat(),'band':{'min':'103.896','max':'104.104'}, 'slippage_pct':'0.10'})
    proof={'_web_venue_market_quote':quote,'_web_market_confirmation_quote':quote,'_signed_market_preview_token':token}
    if case=='fresh':
        await persist_reviewed_fixture(fixture.creator, str(fixture.actor.id),fixture.db,
                    **proof,**rec_args)
        assert fixture.db.add.call_args_list[0].args[0].entry==Decimal('104')
        event=event_data(fixture)
        assert event['observed_price']=='104' and event['venue_observed_at']==quote.observed_at.isoformat()
        assert event['execution_evidence'] is False
    else:
        with pytest.raises(core.RecommendationValidationError):
            await persist_reviewed_fixture(fixture.creator, str(fixture.actor.id),fixture.db,
                        **proof,**rec_args)
        fixture.db.add.assert_not_called()
    fixture.price.get_cached_price.assert_not_awaited()


@pytest.mark.asyncio
async def test_web_market_runs_through_the_real_admission_creator_and_idempotency(registry, monkeypatch):
    from capitalguard.application.services.web_command_service import WebCommandService
    from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent
    from tests.test_p1_unified_activation_20261206 import _service, _analyst, PAYLOAD
    session = registry()
    svc, announced = _service(monkeypatch)
    route = WebCommandService()
    actor, channel = _analyst(session)
    recommendation = dict(PAYLOAD, market='Spot', order_type='MARKET', entry=Decimal('0'),
                          target_channel_ids={channel.telegram_channel_id})
    quote = CardObservedQuote('BTCUSDT','Spot','BINANCE_WS',Decimal('104'),datetime.now(timezone.utc))
    from capitalguard.config import settings as _settings
    monkeypatch.setattr(_settings, "API_KEY", "test-preview-binding-key")
    from capitalguard.domain.preview_binding import issue_preview_token, recommendation_content_hash
    from capitalguard.application.services.web_command_service import WebMarketPreviewAlreadyUsed
    recommendation['market_slippage_pct']='0.10'
    svc.alert_service.observed_card_quote.return_value=quote
    kwargs=dict(actor_telegram_id=actor.telegram_user_id, idempotency_key='web-venue-canonical-1',
                creation_service=svc,recommendation=recommendation,
                preview_token=issue_preview_token(_settings.API_KEY, actor.telegram_user_id,
                    recommendation_content_hash(recommendation, '104'), market_observation={
                        'source':quote.source,'observed_at':quote.observed_at.isoformat(),'band':{'min':'103.896','max':'104.104'},'slippage_pct':'0.10'}))
    svc.schedule_activation_after_commit=Mock()  # isolated evidence commit, no activation
    first=await route.confirm_analyst_recommendation(session,reviewed_market_entry='104',**kwargs)
    session.commit()
    assert first['ok'] and first['replayed'] is False
    assert session.query(Recommendation).one().entry==Decimal('104')
    assert session.query(RecommendationEvent).one().event_data['venue_observed_at']==quote.observed_at.isoformat()
    svc.alert_service.observed_card_quote.return_value=None
    with pytest.raises(WebMarketPreviewAlreadyUsed):
        await route.confirm_analyst_recommendation(session,reviewed_market_entry='104',**kwargs)
    assert session.query(Recommendation).count()==1
    svc.price_service.get_cached_price.assert_not_awaited()
    announced.assert_not_awaited()
    session.rollback()  # no live post-commit activation and no real delivery


@pytest.mark.asyncio
async def test_market_confirmation_reads_futures_rest_cache_without_an_issuer_call(monkeypatch):
    from capitalguard.application.services import price_service as prices
    from capitalguard.infrastructure.pricing import binance
    monkeypatch.setenv('MARKET_DATA_PROVIDER','binance')
    monkeypatch.setattr(prices,'price_cache',prices.InMemoryCache(ttl_seconds=10))
    issuer=AsyncMock(side_effect=AssertionError('confirmation cannot refetch prices'))
    monkeypatch.setattr(binance.BinancePricing,'get_timed_futures_price',issuer)
    svc=prices.PriceService()
    from capitalguard.application.services.web_venue_quote import resolve_web_venue_quote
    assert await resolve_web_venue_quote(svc,None,'BTCUSDT','Futures',cached_only=True)==(None,0)
    ts=datetime.now(timezone.utc)
    quote=CardObservedQuote('BTCUSDT','Futures','BINANCE_REST',Decimal('104'),ts)
    prices.price_cache.set('price:venue-observed:futures:BTCUSDT',quote)
    found, age=await resolve_web_venue_quote(svc,None,'BTCUSDT','Futures',cached_only=True)
    assert found is quote and 0 < age <= 10000
    issuer.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['/api/webapp/create','/api/webapp/recommendations/confirm'])
@pytest.mark.parametrize('case', ['same_price_new_tick','price_moved','expired','missing_review','bad_review'])
async def test_reviewed_market_basis_is_checked_before_any_create(monkeypatch, app, registry, path, case):
    from contextlib import nullcontext
    from unittest.mock import Mock
    from capitalguard.infrastructure.db.models import Recommendation, WebCommandAudit
    from tests.test_p1_unified_activation_20261206 import _service, _analyst
    session=registry()
    svc, announced=_service(monkeypatch)
    analyst,channel=_analyst(session)
    now=datetime.now(timezone.utc)
    current=[CardObservedQuote('BTCUSDT','Spot','BINANCE_WS',Decimal('100'),now-timedelta(seconds=1))]
    svc.alert_service.observed_card_quote=Mock(side_effect=lambda *_:current[0])
    app.state.services={'creation_service':svc,'price_service':svc.price_service,'alert_service':svc.alert_service}
    monkeypatch.setattr(webapp,'resolve_webapp_actor',lambda *_:analyst.telegram_user_id)
    monkeypatch.setattr(webapp,'session_scope',lambda:nullcontext(session))
    _bind(monkeypatch)
    order=dict(asset='BTCUSDT',market='SPOT',side='LONG',order_type='MARKET',entry=0,
               stop_loss=90, targets_raw='120@100', idempotency_key='market-review-move-fixture', market_slippage_pct='0.10',
               channel_ids=[channel.telegram_channel_id])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://synthetic.invalid') as client:
        pre=(await client.post('/api/webapp/recommendations/preview',json=order)).json()
        price=pre['preview']['entry']
        order['preview_token']=pre['preview_token']
        assert price=='100'
        if case=='missing_review':
            order['entry']=99  # an old fixed-target client cannot use absence as permission
        else:
            order['reviewed_market_entry']=price
        b=Decimal('110' if case=='price_moved' else '100')
        stamp=now-timedelta(seconds=11) if case=='expired' else now
        current[0]=CardObservedQuote('BTCUSDT','Spot','BINANCE_WS',b,stamp)
        if case == 'bad_review':
            # Core issues only valid preview prices. Corrupt the signed payload on the wire.
            order['reviewed_market_entry'] = 'bad'
        result=(await client.post(path,json=order)).json()
    if case in {'price_moved','missing_review','bad_review'}:
        assert result['error']['code']=='MARKET_REVIEW_CHANGED' and result['error']['message']
        if case in {'missing_review','bad_review'}:
            assert svc.alert_service.observed_card_quote.call_count == 1  # only the earlier display/preview
    elif case=='expired':
        assert not result['ok'] and result['error']['message']
    else:
        assert result['ok'] and session.query(Recommendation).one().entry==b
        assert Decimal(session.query(Recommendation).one().targets[0]['price'])==120
    if case in {'price_moved','expired','missing_review','bad_review'}:
        assert session.query(Recommendation).count()==session.query(WebCommandAudit).count()==0
    svc.price_service.get_cached_price.assert_not_awaited()
    announced.assert_not_awaited()
    session.rollback()


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['/api/webapp/create','/api/webapp/recommendations/confirm'])
async def test_small_exact_venue_price_review_matches_database(monkeypatch, app, registry, path):
    from contextlib import nullcontext
    from capitalguard.infrastructure.db.models import Recommendation
    from tests.test_p1_unified_activation_20261206 import _service, _analyst
    session=registry()
    svc,_=_service(monkeypatch)
    actor,channel=_analyst(session)
    exact='0.00012345'
    quote=CardObservedQuote('BTCUSDT','Spot','BINANCE_WS',Decimal(exact),datetime.now(timezone.utc))
    svc.alert_service.observed_card_quote.return_value=quote
    app.state.services={'alert_service':svc.alert_service,'price_service':svc.price_service,'creation_service':svc}
    monkeypatch.setattr(webapp,'resolve_webapp_actor',lambda *_:actor.telegram_user_id)
    monkeypatch.setattr(webapp,'session_scope',lambda:nullcontext(session))
    _bind(monkeypatch)
    body=dict(asset='BTCUSDT',market='SPOT',side='LONG',order_type='MARKET',entry=0,
              stop_loss=0.0001, targets_raw='0.00015@100', idempotency_key='small-venue-price-fixture',
              market_slippage_pct='0.10', channel_ids=[channel.telegram_channel_id])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://synthetic.invalid') as client:
        price=(await client.get('/api/webapp/price?symbol=BTCUSDT&market=Spot&quote_scope=venue')).json()['price_exact']
        preview_response=(await client.post('/api/webapp/recommendations/preview',json=body)).json()
        reviewed=preview_response['preview']['entry']
        assert price == reviewed == exact
        confirm_body={**body,'reviewed_market_entry':reviewed}
        confirm_body['preview_token']=preview_response['preview_token']
        response=(await client.post(path,json=confirm_body)).json()
    assert response['ok'] and session.query(Recommendation).one().entry==Decimal(exact)
    session.rollback()
