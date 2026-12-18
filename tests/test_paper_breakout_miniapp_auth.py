"""Existing Core routes must authenticate the Mini App before doing any work."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tests.venue_symbol_fixture import fixture_venue_catalog
from fastapi import HTTPException

from capitalguard.interfaces.api.routers import webapp
from tests.test_b4a_webapp_hash_compare import TOK, _fields, _sign


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['preview', 'confirm'])
@pytest.mark.parametrize('identity', ['absent', 'tampered', 'valid'])
async def test_breakout_routes_verify_signed_session_before_core(action, identity, monkeypatch):
    monkeypatch.setattr(webapp.settings, 'TELEGRAM_BOT_TOKEN', TOK)
    monkeypatch.setattr(webapp.settings, 'API_KEY', 'disposable-server-key')
    signed = _sign(_fields())
    if identity == 'tampered':
        signed = signed.replace('hash=', 'hash=0', 1)
    body = dict(initData=signed if identity != 'absent' else '', actor_telegram_id=9999,
                asset='BTCUSDT', market='Spot', side='LONG', order_type='BREAKOUT', entry=100, stop_loss=90,
                targets_raw='120@100', channel_ids=[], leverage=None)
    service = SimpleNamespace(market_data_service=fixture_venue_catalog(), preview_recommendation_async=AsyncMock(return_value={'mode':'PREVIEW','order_type':'BREAKOUT','entry':'100'}))
    confirm = AsyncMock(return_value={'ok':True,'publication':{'state':'SAVED','queued_delivery_count':0}})
    monkeypatch.setattr(webapp, 'WebCommandService', lambda: SimpleNamespace(confirm_analyst_recommendation=confirm))
    from contextlib import nullcontext
    monkeypatch.setattr(webapp,'session_scope',nullcontext)
    request=SimpleNamespace(headers={},app=SimpleNamespace(state=SimpleNamespace(services={'creation_service':service})))
    if action == 'preview':
        fn, payload = webapp.preview_recommendation_webapp, webapp.WebAppSignal(**body)
    else:
        fn = webapp.confirm_recommendation_webapp
        payload = webapp.AnalystRecommendationConfirm(**body,idempotency_key='synthetic-request-key-001',preview_token='synthetic-bound-preview')
    if identity != 'valid':
        with pytest.raises(HTTPException) as denied:
            await fn(payload, request)
        assert denied.value.status_code == (403 if identity=='tampered' else 401)
        service.preview_recommendation_async.assert_not_awaited()
        confirm.assert_not_awaited()
    else:
        assert (await fn(payload,request))['ok']
        if action == 'preview':
            args=service.preview_recommendation_async.await_args.kwargs
            assert args['user_id']=='111' and args['order_type']=='BREAKOUT' and not args['target_channel_ids']
            confirm.assert_not_awaited()
        else:
            args=confirm.await_args.kwargs
            assert args['actor_telegram_id']==111 and args['recommendation']['order_type']=='BREAKOUT'
            assert not args['recommendation']['target_channel_ids']
