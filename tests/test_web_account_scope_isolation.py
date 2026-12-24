"""Verify the existing Core row and delivery scopes once the Web actor is established.

No real quote, user, Telegram request or network. The separately tested Web session
boundary establishes which actor is allowed to reach these existing operations.
"""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from capitalguard.application.services import creation_service
from capitalguard.application.services.trade_service import TradeService
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import PublicationDelivery, Recommendation
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from capitalguard.interfaces.api.routers import webapp
from tests.test_plan_open_web_projection_20261215 import _recommendation, _trade
from tests.test_webapp_analyst_preview_confirm import _analyst_and_channel, _creation_service, _recommendation_payload


@pytest.mark.asyncio
async def test_owner_and_assigned_analyst_have_their_own_positions_lists_and_details(db_session, monkeypatch):
    owner, analyst = [_analyst_and_channel(db_session, ident)[0] for ident in (800001, 800002)]
    unassigned = UserRepository(db_session).find_or_create(telegram_id=800003, first_name='Inactive fixture',
                                                             user_type=UserType.TRADER, is_active=False)
    expected = {}
    for actor, assets in ((owner, ['BTCUSDT', 'ETHUSDT']), (analyst, ['SOLUSDT', 'ADAUSDT'])):
        _recommendation(db_session, actor, f'REC-{actor.telegram_user_id:026X}', assets[0], is_shadow=False)
        item = _trade(db_session, actor, f'TRD-{actor.telegram_user_id:026X}', assets[1])
        expected[actor.telegram_user_id] = (assets, item.public_ref)
    trades = TradeService.__new__(TradeService)
    trades.repo = RecommendationRepository()
    from datetime import datetime, timezone
    from decimal import Decimal as _Decimal
    from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
    _observed = datetime.now(timezone.utc)
    def _timed(symbol, **_kw):
        return CardObservedQuote(symbol, 'Spot', 'BINANCE_SPOT_AGGTRADE',
                                 _Decimal('100'), _observed)
    prices = SimpleNamespace(get_cached_price=AsyncMock(return_value=100),
                             get_timed_spot_quote=AsyncMock(side_effect=_timed),
                             get_timed_futures_quote=AsyncMock(side_effect=_timed))
    performance = SimpleNamespace(get_trader_performance_report=Mock(return_value={}),
                                  get_trader_funnel_metrics=Mock(return_value={}))
    request = SimpleNamespace(headers={'authorization': 'Bearer isolated-key'}, app=SimpleNamespace(
        state=SimpleNamespace(services={'trade_service': trades, 'price_service': prices, 'performance_service': performance})))
    monkeypatch.setattr(webapp.settings, 'API_KEY', 'isolated-key')
    monkeypatch.setattr(webapp.settings, 'TELEGRAM_ADMIN_CHAT_ID', str(owner.telegram_user_id))
    monkeypatch.setattr(webapp.settings, 'WEB_PERSONAL_READS_ENABLED', True)
    monkeypatch.setattr(webapp, 'session_scope', lambda: nullcontext(db_session))

    for actor, other in ((owner, analyst), (analyst, owner)):
        ident = actor.telegram_user_id
        assets, ref = expected[ident]
        out = await webapp.get_trader_read_model(ident, request)
        assert set(row['asset'] for row in out['portfolio']['positions']) == set(assets)
        personal = webapp.get_trader_recommendation_read_model.__wrapped__(ident, request)
        assert [row['public_ref'] for row in personal['items']] == [ref]
        assert webapp.get_owned_trader_recommendation_detail.__wrapped__(ident, ref, request)['item']['public_ref'] == ref
        with pytest.raises(HTTPException) as missing:
            webapp.get_owned_trader_recommendation_detail.__wrapped__(ident, expected[other.telegram_user_id][1], request)
        assert missing.value.status_code == 404
    prices.get_cached_price.reset_mock()
    prices.get_timed_spot_quote.reset_mock()
    for ident in (unassigned.telegram_user_id, 800004):
        with pytest.raises(HTTPException) as denied:
            await webapp.get_trader_read_model(ident, request)
        assert denied.value.status_code == 403
    prices.get_cached_price.assert_not_awaited()
    prices.get_timed_spot_quote.assert_not_awaited()


@pytest.mark.asyncio
async def test_assigned_analyst_preview_and_private_notice_do_not_fall_back_to_owner(db_session, monkeypatch):
    owner, owner_channel = _analyst_and_channel(db_session, 800011)
    analyst, analyst_channel = _analyst_and_channel(db_session, 800012)
    monkeypatch.setattr(webapp.settings, 'TELEGRAM_ADMIN_CHAT_ID', str(owner.telegram_user_id))
    service = _creation_service()
    before = db_session.query(Recommendation).count(), db_session.query(PublicationDelivery).count()
    with pytest.raises(ValueError, match='not active'):
        await service.preview_recommendation_async(str(analyst.telegram_user_id), db_session,
            **_recommendation_payload(owner_channel.telegram_channel_id))
    card = await service.preview_recommendation_async(str(analyst.telegram_user_id), db_session,
        **_recommendation_payload(analyst_channel.telegram_channel_id))
    assert [row['id'] for row in card['publication']['channels']] == [analyst_channel.telegram_channel_id]
    assert (db_session.query(Recommendation).count(), db_session.query(PublicationDelivery).count()) == before
    service.notifier = SimpleNamespace(send_private_text=AsyncMock())
    monkeypatch.setattr(creation_service, 'independent_read_session', lambda: nullcontext(db_session))
    await service._notify_user_trade_update(analyst.id, 'Fixture notice, not sent')
    service.notifier.send_private_text.assert_awaited_once_with(chat_id=analyst.telegram_user_id, text='Fixture notice, not sent')


def test_legacy_dashboard_never_reads_a_personal_signal_without_matching_access(db_session, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    owner, other = [_analyst_and_channel(db_session, ident)[0] for ident in (800021, 800022)]
    row = _recommendation(db_session, owner, 'FIXTURE-LEGACY-OWNER', 'BTCUSDT', is_shadow=False)
    repo = RecommendationRepository()
    prices = SimpleNamespace(get_cached_price=AsyncMock(return_value=100))
    app = FastAPI()
    app.state.services = {'lifecycle_service': SimpleNamespace(repo=repo), 'price_service': prices}
    app.include_router(webapp.router)
    monkeypatch.setattr(webapp.settings, 'WEB_PERSONAL_READS_ENABLED', True)
    monkeypatch.setattr(webapp.settings, 'API_KEY', 'isolated-key')
    monkeypatch.setattr(webapp, 'session_scope', lambda: nullcontext(db_session))
    verifier = Mock(return_value={'id': other.telegram_user_id})
    monkeypatch.setattr(webapp, 'validate_telegram_data', verifier)
    url = f'/api/webapp/signal/{row.id}'
    with TestClient(app) as client:
        assert client.get(url).status_code == 403
        verifier.assert_not_called()
        assert client.get(url, params={'actor_telegram_id': owner.telegram_user_id}).status_code == 401
        wrong = client.get(url, headers={'x-capitalguard-dashboard-init-data': 'fixture-other'})
        assert wrong.json() == {'ok': False, 'error': 'Signal not found'}
        prices.get_cached_price.assert_not_awaited()
        own = client.get(url, params={'actor_telegram_id': owner.telegram_user_id}, headers={'Authorization': 'Bearer isolated-key'})
        assert own.json()['signal']['asset'] == 'BTCUSDT'
        assert own.headers['Cache-Control'] == 'private, no-store'
