from contextlib import nullcontext
from decimal import Decimal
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


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['/api/webapp/create','/api/webapp/recommendations/confirm','/api/webapp/recommendations/preview'])
async def test_each_existing_web_form_rejects_invalid_derived_row_before_command(monkeypatch, path):
    app=FastAPI(); app.include_router(webapp.router)
    app.state.services={'creation_service':object()}
    monkeypatch.setattr(webapp,'resolve_webapp_actor',lambda *_:77)
    monkeypatch.setattr(webapp,'session_scope',lambda:nullcontext(object()))
    create=AsyncMock(side_effect=AssertionError('malformed targets must not reach the command'))
    monkeypatch.setattr(webapp.WebCommandService,'confirm_analyst_recommendation',create)
    order=dict(asset='BTCUSDT',market='Spot',side='LONG',order_type='MARKET',entry=0,
               stop_loss=0.0001, targets_raw='0.00015@0 0.00@100',idempotency_key='strict-targets-fixture-1')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://synthetic.invalid') as client:
        response=(await client.post(path,json=order)).json()
    assert response['error']=={'code':'VALIDATION_ERROR','message':'Target 2 must have a positive price and a valid percentage.'}
    create.assert_not_awaited()
    assert parse_targets_list(order['targets_raw'].split())==[{'price':Decimal('0.00015'),'close_percent':100.0}]
