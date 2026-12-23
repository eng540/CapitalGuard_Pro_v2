from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from capitalguard.application.services.market_data_service import MarketDataService
from capitalguard.domain.preview_binding import issue_preview_token, recommendation_content_hash
from capitalguard.infrastructure.db.models import PublicationDelivery, Recommendation, RecommendationEvent, WebCommandAudit
from capitalguard.interfaces.api.routers import webapp
from tests.test_webapp_analyst_preview_confirm import _analyst_and_channel, _creation_service
from tests.venue_symbol_fixture import fixture_venue_catalog


def _case(db_session, monkeypatch, symbol='NOEXCHANGELISTTESTUSDT', *, catalog=None):
    actor, channel = _analyst_and_channel(db_session)
    service = _creation_service(price=None)
    if catalog is not None:
        service.market_data_service = catalog
    # Positive membership control is stopped immediately before the writer. No record is created in these tests.
    service.create_and_publish_recommendation_async = AsyncMock(side_effect=RuntimeError('test writer sentinel'))
    service.schedule_activation_after_commit = Mock()
    monkeypatch.setattr(webapp.settings, 'API_KEY', 'synthetic-local-symbol-guard-key')
    monkeypatch.setattr(webapp, 'resolve_webapp_actor', lambda *_: actor.telegram_user_id)
    monkeypatch.setattr(webapp, 'session_scope', lambda: nullcontext(db_session))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(services={'creation_service': service})))
    payload = dict(asset=symbol, side='LONG', market='Futures', order_type='LIMIT', entry=100,
                   stop_loss=95, targets_raw='110@100', channel_ids=[channel.telegram_channel_id])
    draft = webapp.WebAppSignal(**payload)
    return actor.telegram_user_id, service, request, payload, draft


def _no_writes(session):
    assert all(session.query(model).count() == 0 for model in
               (Recommendation, RecommendationEvent, PublicationDelivery, WebCommandAudit))


@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['preview', 'confirm', 'legacy'])
async def test_unknown_market_symbol_fails_without_a_record_or_writer_call(db_session, monkeypatch, method):
    actor, svc, request, payload, draft = _case(db_session, monkeypatch)
    if method == 'preview':
        result = await webapp.preview_recommendation_webapp(draft, request)
    else:
        # Model a valid same-content signed preview from before the change.
        token = issue_preview_token(webapp.settings.API_KEY, actor,
                                    recommendation_content_hash(webapp._web_recommendation_from_payload(draft)))
        if method == 'legacy':
            from fastapi import Response
            result = await webapp.create_trade_webapp(webapp.LegacyWebAppSignal(**payload, preview_token=token),
                                                     request, Response())
        else:
            result = await webapp.confirm_recommendation_webapp(
                webapp.AnalystRecommendationConfirm(**payload, preview_token=token), request)
    assert result['ok'] is False
    assert result['error']['code'] == 'UNSUPPORTED_VENUE_SYMBOL'
    assert 'الرمز غير مدعوم في المنصة والسوق المحددين' in result['error']['message']
    svc.create_and_publish_recommendation_async.assert_not_awaited()
    svc.schedule_activation_after_commit.assert_not_called()
    _no_writes(db_session)


@pytest.mark.asyncio
@pytest.mark.parametrize('symbol', ['BTCUSDT', 'BTC'])
async def test_known_limit_preserves_written_entry_through_admission(db_session, monkeypatch, symbol):
    _, svc, request, payload, draft = _case(db_session, monkeypatch, symbol,
                                           catalog=fixture_venue_catalog(futures=('BTCUSDT',)))
    preview = await webapp.preview_recommendation_webapp(draft, request)
    assert preview['ok'] and preview['preview']['entry'] == '100.0'
    assert preview['preview']['live_price'] is None
    await webapp.confirm_recommendation_webapp(
        webapp.AnalystRecommendationConfirm(**payload, preview_token=preview['preview_token']), request)
    svc.create_and_publish_recommendation_async.assert_awaited_once()
    assert svc.create_and_publish_recommendation_async.await_args.kwargs['entry'] == draft.entry
    assert svc.create_and_publish_recommendation_async.await_args.kwargs['order_type'] == 'LIMIT'
    assert svc.create_and_publish_recommendation_async.await_args.kwargs['asset'] == symbol
    # Stage-5 LIMIT side guard consults the live quote once at admission
    # (unavailable here, so creation proceeds and monitoring holds for a
    # touch); the written entry is preserved exactly, never substituted.
    svc.price_service.get_cached_price.assert_awaited_once()
    svc.schedule_activation_after_commit.assert_not_called()
    _no_writes(db_session)


def _market_status(catalog, symbol, market, venue='binance'):
    return catalog.trading_symbol_status(venue=venue, symbol=symbol, market=market)


@pytest.mark.asyncio
async def test_partial_total_and_malformed_fetches_keep_last_observed_exact_catalogs(monkeypatch, caplog):
    import logging
    catalog = MarketDataService()
    catalog.provider = 'binance'
    rows = {'Spot': [{'symbol': 'SOLUSDT', 'status': 'TRADING'}], 'Futures-USD-M': [],
            'Futures-COIN-M': [{'symbol': 'COINPERP', 'status': 'TRADING'}]}
    monkeypatch.setattr(catalog, '_fetch_from_binance_endpoint', AsyncMock(side_effect=lambda _, market, _url: (market, rows[market])))
    with caplog.at_level(logging.INFO, logger="uvicorn.error.capitalguard.market_catalog"):
        await catalog._refresh_binance_cache()
    assert any('venue=binance endpoint=Spot listed=1 trading=1' in r.message for r in caplog.records)
    assert _market_status(catalog, 'SOLUSDT', 'Spot') is True
    assert _market_status(catalog, 'COINPERP', 'Spot') is False
    assert _market_status(catalog, 'COINPERP', 'Futures') is None  # USD-M never observed, not COIN-M
    rows['Futures-USD-M'] = [{'symbol': 'PAUSEDUSDT', 'status': 'BREAK'}, {'symbol': 'BTCUSDT', 'status': 'TRADING'}]
    rows['Spot'] = []
    await catalog._refresh_binance_cache()
    assert _market_status(catalog, 'SOLUSDT', 'Spot') is True  # partial kept Spot
    assert _market_status(catalog, 'COINPERP', 'Futures') is False
    assert _market_status(catalog, 'PAUSEDUSDT', 'Futures') is False
    assert _market_status(catalog, 'BTC', 'Futures') is True
    rows['Futures-USD-M'] = [{'symbol': 'INVALID_MISSING_STATUS'}]
    rows['Futures-COIN-M'] = []
    await catalog._refresh_binance_cache()
    assert catalog.binance_blocked is True  # all endpoints failed
    assert _market_status(catalog, 'BTCUSDT', 'Futures') is True
    assert _market_status(catalog, 'SOLUSDT', 'Spot') is True
    assert _market_status(catalog, 'INVALID_MISSING_STATUS', 'Futures') is False
    # Simulate the legacy CoinGecko display cache. It cannot change membership.
    catalog._symbols_cache = {'OTHERUSDT': {'markets': {'Futures-USD-M'}}}
    catalog._cache_populated = True
    assert _market_status(catalog, 'OTHERUSDT', 'Futures') is False


def test_unobserved_venue_cannot_borrow_binance_membership_and_second_venue_can_have_its_own_symbol():
    catalog = fixture_venue_catalog()
    assert _market_status(catalog, 'BTCUSDT', 'Futures', 'separate-venue') is None
    catalog._venue_trading_symbols[('separate-venue', 'FUTURES')] = frozenset({'OWNPAIR'})
    assert _market_status(catalog, 'OWNPAIR', 'Futures', 'separate-venue') is True
    assert _market_status(catalog, 'BTCUSDT', 'Futures', 'separate-venue') is False
    assert _market_status(catalog, 'OWNPAIR', 'Futures', 'binance') is False


@pytest.mark.asyncio
async def test_periodic_refresh_replaces_healthy_market_and_honors_open_breaker(monkeypatch):
    from capitalguard.application.services import market_data_service as module
    catalog = fixture_venue_catalog()
    clock = [100]
    monkeypatch.setattr(module, 'time', SimpleNamespace(time=lambda: clock[0]))
    rows = {'Spot': [{'symbol': 'NEWUSDT', 'status': 'TRADING'}], 'Futures-USD-M': [], 'Futures-COIN-M': []}
    fetch = AsyncMock(side_effect=lambda _, market, _url: (market, rows[market]))
    fallback = AsyncMock()
    monkeypatch.setattr(catalog, '_fetch_from_binance_endpoint', fetch)
    monkeypatch.setattr(catalog, '_refresh_coingecko_cache', fallback)
    await catalog._refresh_catalog_on_tick()  # healthy: replace exactly the refreshed market
    assert _market_status(catalog, 'NEWUSDT', 'Spot') is True
    assert _market_status(catalog, 'BTCUSDT', 'Spot') is False
    assert _market_status(catalog, 'BTCUSDT', 'Futures') is True
    assert fetch.await_count == 3
    fallback.assert_not_awaited()
    catalog.binance_blocked = True
    catalog.binance_retry_after = 200
    await catalog._refresh_catalog_on_tick()
    assert fetch.await_count == 3  # no Binance or additional CoinGecko call during open cooldown
    fallback.assert_not_awaited()
    clock[0] = 200
    rows['Spot'] = []  # half-open attempt fails; existing breaker and fallback run
    await catalog._refresh_catalog_on_tick()
    assert fetch.await_count == 6
    fallback.assert_awaited_once()
    assert catalog.binance_blocked and catalog.binance_retry_after > 200
    assert _market_status(catalog, 'NEWUSDT', 'Spot') is True  # no fallback erased it
