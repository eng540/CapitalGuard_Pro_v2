from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from capitalguard.config import settings
from capitalguard.domain import preview_binding
from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent, WebCommandAudit
from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
from capitalguard.interfaces.api.routers import webapp
from tests.test_p1_unified_activation_20261206 import _service, _analyst, registry  # noqa


@pytest.mark.asyncio
@pytest.mark.parametrize('market,side,sl,targets', [('Spot','LONG',95,'110@40 115@60'),('Futures','SHORT',115,'95@40 90@60')])
@pytest.mark.parametrize('pct,current,accepted', [(None,'104.05', True),('0.25','104.22',True),
                                                  (None,'104.20',False),('0.25','103.70',False)])
async def test_signed_slippage_input_derives_band_and_persists_confirm_venue_price(registry, monkeypatch, market, side, sl, targets, pct, current, accepted):
    db = registry(); actor, channel = _analyst(db)
    service, announced = _service(monkeypatch)
    service.schedule_activation_after_commit = Mock()
    monkeypatch.setattr(settings,'API_KEY','unified-slippage-fixture-only')
    monkeypatch.setattr(webapp,'resolve_webapp_actor',lambda *_: actor.telegram_user_id)
    monkeypatch.setattr(webapp,'session_scope',lambda: nullcontext(db))
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(services={'creation_service':service})))
    now = datetime.now(timezone.utc)
    service.alert_service.observed_card_quote.return_value = CardObservedQuote('BTCUSDT',market,'BINANCE_WS',Decimal('104'),now)
    body = dict(asset='BTCUSDT', market=market, side=side, order_type='MARKET', entry=0, stop_loss=sl,
                targets_raw=targets, channel_ids=[channel.telegram_channel_id])
    if pct is not None: body['market_slippage_pct'] = pct
    view = await webapp.preview_recommendation_webapp(webapp.WebAppSignal(**body),req)
    assert view['ok'] is True, view
    assert view['preview']['market_slippage_pct'] == (pct or '0.10')
    lo,hi = ('103.7400','104.2600') if pct else ('103.896','104.104')
    assert tuple(Decimal(view['preview']['market_entry_band'][k]) for k in ('min','max')) == (Decimal(lo),Decimal(hi))
    assert view['preview']['initial_lifecycle_status'] == 'ACTIVE'
    assert view['preview']['market_review_observed_at'] == now.isoformat()
    assert Decimal(view['preview']['worst_case_reward_risk_ratio']) > 0
    assert db.query(Recommendation).count()==0
    current_at = datetime.now(timezone.utc)-timedelta(milliseconds=1)
    service.alert_service.observed_card_quote.return_value = CardObservedQuote('BTCUSDT',market,'BINANCE_WS',Decimal(current),current_at)
    result = await webapp.confirm_recommendation_webapp(webapp.AnalystRecommendationConfirm(**body,
        reviewed_market_entry='104',preview_token=view['preview_token']),req)
    assert result['ok'] is accepted,result
    if accepted:
        rec = db.query(Recommendation).one(); event=db.query(RecommendationEvent).one().event_data
        assert rec.entry==Decimal(current) and rec.status.value=='ACTIVE'
        assert event['venue_observed_at']==current_at.isoformat() and event['reviewed_venue_observed_at']==now.isoformat()
        assert event['execution_evidence'] is False and Decimal(result['market_confirmation']['venue_price'])==Decimal(current)
    else:
        assert result['error']['code']=='MARKET_REVIEW_CHANGED'
        assert current in result['error']['message'] and '104' in result['error']['message'] and (pct or '0.10') in result['error']['message']
        assert db.query(Recommendation).count()==db.query(WebCommandAudit).count()==0
        service.schedule_activation_after_commit.assert_not_called()
    announced.assert_not_awaited()


@pytest.mark.asyncio
async def test_spot_confirmation_reuses_only_genuine_cached_trade_timestamp():
    from capitalguard.application.services.web_venue_quote import resolve_web_venue_quote
    from capitalguard.infrastructure.pricing.binance import BinancePricing
    now=datetime.now(timezone.utc)
    stale=CardObservedQuote('BTCUSDT','Spot','BINANCE_SPOT_AGGTRADE',Decimal('123.4'),now-timedelta(seconds=11))
    new=CardObservedQuote('BTCUSDT','Spot','BINANCE_SPOT_AGGTRADE',Decimal('123.4'),now-timedelta(seconds=1))
    read=AsyncMock(side_effect=[new,stale])
    result=await resolve_web_venue_quote(SimpleNamespace(get_timed_spot_quote=read),None,'BTCUSDT','Spot',cached_only=True,clock=lambda:now)
    assert result==(new,9000)
    read.assert_awaited_once_with('BTCUSDT',cached_only=True)
    bad=await resolve_web_venue_quote(SimpleNamespace(get_timed_spot_quote=read),None,'BTCUSDT','Spot',cached_only=True,clock=lambda:now)
    assert bad==(None,0)
    assert hasattr(BinancePricing,'get_timed_spot_price')
