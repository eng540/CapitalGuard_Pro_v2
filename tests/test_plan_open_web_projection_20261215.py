"""Both existing Web open views must fence PLAN at the ORM boundary, not on a lossy entity."""
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from capitalguard.application.services.trade_service import TradeService
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum, UserTrade, UserTradeStatusEnum
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from capitalguard.interfaces.api.routers import webapp
from tests.test_recommendation_entry_plan_lifecycle_20261215 import plan_pg_session


class RecordingRepository(RecommendationRepository):
    def __init__(self):
        self.converted_trade_refs = []
        self.converted_recommendation_refs = []

    def _to_entity_from_user_trade(self, trade):
        self.converted_trade_refs.append(trade.public_ref)
        return super()._to_entity_from_user_trade(trade)

    def _to_entity(self, recommendation):
        self.converted_recommendation_refs.append(recommendation.public_ref)
        return super()._to_entity(recommendation)


def _recommendation(db, user, ref, symbol, **scope):
    row = Recommendation(analyst_id=user.id, public_ref=ref, asset=symbol, side='LONG', entry=100, stop_loss=90,
                         market='Spot', targets=[{'price': '120', 'close_percent': 100}],
                         status=RecommendationStatusEnum.ACTIVE, **scope)
    db.add(row)
    db.flush()
    return row


def _trade(db, actor, ref, symbol, **scope):
    row = UserTrade(user_id=actor.id, public_ref=ref, asset=symbol, side='LONG', entry=100, stop_loss=90,
                    market='Spot', targets=[{'price': '120', 'close_percent': 100}],
                    status=UserTradeStatusEnum.ACTIVATED, **scope)
    db.add(row)
    db.flush()
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize('route', ['portfolio', 'trader-dashboard'])
@pytest.mark.parametrize('backend', ['db_session', 'plan_pg_session'])
async def test_web_open_views_whitelist_scalar_source_before_converting_or_pricing(request, monkeypatch, route, backend):
    db_session = request.getfixturevalue(backend)
    actor_id = 912345 if route == "portfolio" else 912355
    ref = lambda label: f"SYNTH-{actor_id}-{label}"
    repo_users = UserRepository(db_session)
    actor = repo_users.find_or_create(telegram_id=actor_id, first_name='Synthetic reader', user_type=UserType.ANALYST, is_active=True)
    owner = repo_users.find_or_create(telegram_id=actor_id+1, first_name='Synthetic owner', user_type=UserType.ANALYST)
    good_trade = _trade(db_session, actor, ref('OPEN-TRADE'), 'BTCUSDT')
    good_rec = _recommendation(db_session, actor, ref('OPEN-REC'), 'ETHUSDT')

    repo = RecordingRepository()
    trades = TradeService.__new__(TradeService)
    trades.repo = repo
    from datetime import datetime, timezone
    from decimal import Decimal as _Decimal
    from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
    _observed = datetime.now(timezone.utc)
    def _timed(symbol, **_kw):
        return CardObservedQuote(symbol, 'Spot', 'BINANCE_SPOT_AGGTRADE',
                                 _Decimal('101'), _observed)
    price = NS(get_cached_price=AsyncMock(return_value=101.0),
               get_timed_spot_quote=AsyncMock(side_effect=_timed),
               get_timed_futures_quote=AsyncMock(side_effect=_timed))
    perf = NS(get_trader_performance_report=Mock(return_value={'synthetic': 0}),
              get_trader_funnel_metrics=Mock(return_value={'synthetic': 0}))
    request = NS(headers={}, app=NS(state=NS(services={'trade_service': trades, 'price_service': price,
                                                      'performance_service': perf})))
    monkeypatch.setattr(webapp, 'session_scope', lambda: nullcontext(db_session))
    monkeypatch.setattr(webapp, 'validate_telegram_data', lambda *_: {'id': actor_id})
    monkeypatch.setattr(webapp, 'require_core_service_key', lambda *_: None)

    async def read_view():
        if route == 'portfolio':
            return await webapp.get_user_portfolio('synthetic-init-data', request)
        reply = await webapp.get_trader_read_model(actor_id, request)
        return {key: value for key, value in reply.items() if key != 'as_of'}

    baseline = await read_view()
    assert baseline['ok']
    assert repo.converted_trade_refs == [good_trade.public_ref]
    assert repo.converted_recommendation_refs == [good_rec.public_ref]
    repo.converted_trade_refs.clear()
    repo.converted_recommendation_refs.clear()
    price.get_cached_price.reset_mock()
    price.get_timed_spot_quote.reset_mock()

    src = _recommendation(db_session, owner, ref('PRIVATE-SOURCE'), 'SOLUSDT', native_order_kind='PLAN')
    _trade(db_session, actor, ref('SHAPED-AS-SCALAR'), 'SOLUSDT', source_recommendation_id=src.id)
    _trade(db_session, actor, ref('MALFORMED-TERMS'), 'BNBUSDT', entry_plan_terms='invalid')
    _recommendation(db_session, actor, ref('POLICY-ONLY'), 'DOGEUSDT', native_price_policy='ENGINE_PLAN')
    _recommendation(db_session, actor, ref('BROKEN-KIND'), 'XRPUSDT', native_order_kind='UNKNOWN')
    _trade(db_session, owner, ref('OTHER-TRADER'), 'ADAUSDT')
    result = await read_view()
    assert result == baseline
    assert repo.converted_trade_refs == [good_trade.public_ref]
    assert repo.converted_recommendation_refs == [good_rec.public_ref]
    priced = (price.get_cached_price if route == 'portfolio'
              else price.get_timed_spot_quote)
    assert {call.args[0] for call in priced.await_args_list} == {'BTCUSDT', 'ETHUSDT'}


@pytest.mark.asyncio
async def test_unauthenticated_web_reads_do_not_reach_projection_or_quote_cache(monkeypatch):
    from fastapi import HTTPException

    def refuse(*_):
        raise HTTPException(status_code=401)

    monkeypatch.setattr(webapp, 'validate_telegram_data', refuse)
    monkeypatch.setattr(webapp, 'require_core_service_key', refuse)
    session = Mock()
    monkeypatch.setattr(webapp, 'session_scope', session)
    trade = NS(get_open_positions_for_user=Mock())
    price = NS(get_cached_price=AsyncMock())
    request = NS(headers={}, app=NS(state=NS(services={'trade_service': trade, 'price_service': price})))
    result = await webapp.get_user_portfolio('', request)
    assert result['ok'] is False
    with pytest.raises(HTTPException) as error:
        await webapp.get_trader_read_model(123, request)
    assert error.value.status_code == 401
    session.assert_not_called()
    trade.get_open_positions_for_user.assert_not_called()
    price.get_cached_price.assert_not_awaited()
