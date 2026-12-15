from contextlib import nullcontext
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from capitalguard.interfaces.api.routers import webapp
from capitalguard.interfaces.telegram.parsers import parse_targets_list


@pytest.mark.parametrize('raw', ['0.00015@0 0.00@100', '0.00@100', '0.00015@80 junk@20', '0.00015@abc', '0.00015@'])
def test_strict_parse_refuses_instead_of_reassigning(raw):
    with pytest.raises(ValueError, match='Target [12] must have a positive price and a valid percentage'):
        parse_targets_list(raw.split(), strict=True)


@pytest.mark.parametrize('raw', ['0.00015@60 0.00017@40', '0.00015@0 0.00017@100', '0.00015 0.00017', '110@100'])
def test_valid_manual_and_derived_rows_are_unchanged(raw):
    assert parse_targets_list(raw.split(), strict=True) == parse_targets_list(raw.split())


@pytest.mark.parametrize('raw', ['0.00015@0', '0.00015@0 0.00017@0', '0.00015 0.00017@0'])
def test_explicit_zero_is_not_omitted_shorthand(raw):
    with pytest.raises(ValueError, match='Explicit target percentages require at least one positive share'):
        parse_targets_list(raw.split(), strict=True)
    assert parse_targets_list(raw.split())[-1]['close_percent'] == 100.0  # no change to non-Web default


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['/api/webapp/create','/api/webapp/recommendations/confirm','/api/webapp/recommendations/preview'])
@pytest.mark.parametrize('raw, message', [
    ('0.00015@0 0.00@100','Target 2 must have a positive price and a valid percentage.'),
    ('0.00015@0 0.00017@0','Explicit target percentages require at least one positive share.'),
    ('0.00015@50 0.00017@-20','Target 2 must have a positive price and a valid percentage.'),
])

async def test_each_existing_web_form_rejects_invalid_derived_row_before_command(monkeypatch, path, raw, message):
    app=FastAPI(); app.include_router(webapp.router)
    app.state.services={'creation_service':object()}
    monkeypatch.setattr(webapp,'resolve_webapp_actor',lambda *_:77)
    monkeypatch.setattr(webapp,'session_scope',lambda:nullcontext(object()))
    create=AsyncMock(side_effect=AssertionError('malformed targets must not reach the command'))
    monkeypatch.setattr(webapp.WebCommandService,'confirm_analyst_recommendation',create)
    order=dict(asset='BTCUSDT',market='Spot',side='LONG',order_type='MARKET',entry=0,
               stop_loss=0.0001, targets_raw=raw,idempotency_key='strict-targets-fixture-1')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://synthetic.invalid') as client:
        response=(await client.post(path,json=order)).json()
    assert response['error']=={'code':'VALIDATION_ERROR','message':message}
    create.assert_not_awaited()
    if '@-' not in raw:  # non-strict legacy defaulting is only exercised by the zero-share cases
        assert parse_targets_list(order['targets_raw'].split())[-1]['close_percent']==100.0

@pytest.mark.parametrize('raw', ['0.00015@-20', '0.00015@50 0.00017@-20', '0.00015@-0.5'])
def test_strict_rejects_negative_share(raw):
    with pytest.raises(ValueError, match='must have a positive price and a valid percentage'):
        parse_targets_list(raw.split(), strict=True)
