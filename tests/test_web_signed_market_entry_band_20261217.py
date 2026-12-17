"""Signed, bounded Web MARKET preview is the price authority for the writer."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from capitalguard.domain import preview_binding
from capitalguard.config import settings
from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent, WebCommandAudit
from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
from capitalguard.interfaces.api.routers import webapp
from tests.test_p1_unified_activation_20261206 import _service, _analyst, registry  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize('market', ['Spot', 'Futures'])
@pytest.mark.parametrize('case', ['one_cent_moves', 'preflight_older_than_10s', 'outside_range', 'outside_at_confirm', 'stale_at_confirm', 'expired', 'stop_change', 'target_change', 'share_change', 'channel_change', 'bounds_change', 'entry_change', 'lower_equals_entry', 'upper_equals_entry', 'inverted', 'cross_stop', 'cross_target', 'missing_band', 'replayed'])
async def test_signed_web_market_preview_authorizes_only_its_exact_fresh_terms(registry, monkeypatch, market, case):
    session = registry()
    actor, channel = _analyst(session)
    svc, announced = _service(monkeypatch)
    svc.schedule_activation_after_commit = Mock()
    monkeypatch.setattr(settings, 'API_KEY', 'isolated-signed-market-band-key')
    monkeypatch.setattr(webapp, 'resolve_webapp_actor', lambda *_: actor.telegram_user_id)
    monkeypatch.setattr(webapp, 'session_scope', lambda: nullcontext(session))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(services={'creation_service': svc})))
    at = datetime.now(timezone.utc) - timedelta(seconds=1)
    value = Decimal('104.00')
    orig = CardObservedQuote('BTCUSDT', market, 'BINANCE_WS', value, at)
    svc.alert_service.observed_card_quote.return_value = orig
    body = dict(asset='BTCUSDT', market=market, side='LONG', order_type='MARKET', entry=0, stop_loss=95,
                targets_raw='110@40 115@60', notes='isolated paper fixture', channel_ids=[channel.telegram_channel_id],
                market_entry_band={'min': '104.01' if case == 'outside_range' else '103.90', 'max': '104.10'})
    preview_rejects = {
        'lower_equals_entry': {'min': '104', 'max': '104.1'}, 'upper_equals_entry': {'min': '103.9', 'max': '104'},
        'inverted': {'min': '105', 'max': '104'}, 'cross_stop': {'min': '94', 'max': '104.10'},
        'cross_target': {'min': '103.90', 'max': '110'},
    }
    if case in preview_rejects:
        body['market_entry_band'] = preview_rejects[case]
    elif case == 'missing_band':
        body.pop('market_entry_band')
    elif case == 'preflight_older_than_10s':
        svc.alert_service.observed_card_quote.return_value = CardObservedQuote('BTCUSDT', market, 'BINANCE_WS', value, at - timedelta(seconds=11))
    preview = await webapp.preview_recommendation_webapp(webapp.WebAppSignal(**body), request)
    assert session.query(Recommendation).count() == 0
    if case in preview_rejects or case in ('outside_range', 'missing_band', 'preflight_older_than_10s'):
        assert preview['ok'] is False
        assert session.query(WebCommandAudit).count() == 0
        return
    assert preview['ok'] is True, preview
    confirm = dict(body, reviewed_market_entry=preview['preview']['entry'], preview_token=preview['preview_token'])
    latest = CardObservedQuote('BTCUSDT', market, 'BINANCE_WS', Decimal('104.01'), datetime.now(timezone.utc))
    if case in ('one_cent_moves', 'replayed'):
        svc.alert_service.observed_card_quote.return_value = latest
    elif case == 'outside_at_confirm':
        svc.alert_service.observed_card_quote.return_value = CardObservedQuote('BTCUSDT', market, 'BINANCE_WS', Decimal('104.11'), latest.observed_at)
    elif case == 'stale_at_confirm':
        svc.alert_service.observed_card_quote.return_value = CardObservedQuote('BTCUSDT', market, 'BINANCE_WS', value, at - timedelta(seconds=11))
    elif case == 'expired':
        clock = preview_binding.time.time()
        monkeypatch.setattr(preview_binding, 'time', SimpleNamespace(time=lambda: clock + preview_binding.PREVIEW_TOKEN_TTL_SECONDS + 1))
    elif case == 'stop_change':
        confirm['stop_loss'] = 96
    elif case == 'target_change':
        confirm['targets_raw'] = '111@40 115@60'
    elif case == 'share_change':
        confirm['targets_raw'] = '110@39 115@61'
    elif case == 'channel_change':
        confirm['channel_ids'] = []
    elif case == 'bounds_change':
        confirm['market_entry_band'] = {'min': '103.80', 'max': '104.20'}
    elif case == 'entry_change':
        confirm['reviewed_market_entry'] = '104.01'
    result = await webapp.confirm_recommendation_webapp(webapp.AnalystRecommendationConfirm(**confirm), request)
    if case not in ('one_cent_moves', 'replayed'):
        assert result['ok'] is False, result
        assert session.query(Recommendation).count() == 0
        assert session.query(WebCommandAudit).count() == 0
        return
    assert result['ok'] is True, result
    assert preview['preview']['market_entry_band'] == {'min': '103.90', 'max': '104.10'}
    assert datetime.fromisoformat(preview['preview']['market_review_expires_at']) > at + timedelta(seconds=599)
    assert preview['preview']['market_entry_band_width_pct'] == '0.1923'
    assert result['market_confirmation']['venue_price'] == '104.01'
    assert result['market_confirmation']['delta_from_reviewed_entry'] == '0.01'
    assert session.query(Recommendation).one().entry == value
    assert session.query(RecommendationEvent).one().event_data['venue_observed_at'] == at.isoformat()
    event = session.query(RecommendationEvent).one().event_data
    assert event['confirmed_venue_price'] == '104.01' and event['confirmed_price_delta'] == '0.01'
    assert event['confirmed_venue_observed_at'] == latest.observed_at.isoformat()
    assert svc.alert_service.observed_card_quote.call_count == 2
    if case == 'replayed':
        replay = await webapp.confirm_recommendation_webapp(webapp.AnalystRecommendationConfirm(**confirm), request)
        assert replay['ok'] is False
        assert session.query(Recommendation).count() == 1
    announced.assert_not_awaited()
