from contextlib import nullcontext
from decimal import Decimal
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import AsyncMock
import json

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.web_command_service import WebCommandService
from capitalguard.domain.entities import UserTradeStatus
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, WebCommandAudit
from capitalguard.interfaces.api.routers import webapp
from tests.test_closed_results_archive import ACTOR, OTHER, accounts, _request  # noqa: F401


KEY = 'test-opaque-command-key-01'


def _trade(session, user, ref):
    trade = UserTrade(user_id=user.id, public_ref=ref, asset='BTCUSDT', market='Spot', side='LONG', entry=Decimal(100),
        stop_loss=Decimal(90), targets=[], status=UserTradeStatus.ACTIVATED, open_size_percent=Decimal(100))
    session.add(trade)
    session.flush()
    return trade


def _outcome(session, monkeypatch, *, ref, action='partial', key=KEY, actor=ACTOR, route_actor=None, value=None):
    monkeypatch.setattr(webapp, 'independent_read_session', lambda: nullcontext(session))
    if value is None and action in ("partial", "entry"):
        value = Decimal(25 if action == "partial" else 101)
    body = webapp.UserTradeOutcomeRequest(actor_telegram_id=actor, public_ref=ref, action=action, idempotency_key=key, review_value=value)
    response = unwrap(webapp.read_owned_user_trade_command_outcome)(route_actor or actor, body, _request())
    assert response.headers['cache-control'] == 'private, no-store'
    return json.loads(response.body)


@pytest.mark.asyncio
async def test_actual_partial_commits_and_lost_response_is_recovered_without_another_trade_write(db_session, accounts, monkeypatch):
    mine, _ = accounts
    trade = _trade(db_session, mine, 'TR-ACTUAL')
    tid = trade.id
    life = LifecycleService(None, notifier=None)
    life._notify_trade_event = AsyncMock()
    price = SimpleNamespace(get_cached_price=AsyncMock(return_value=110.0))
    assert _outcome(db_session, monkeypatch, ref=trade.public_ref) == {'state':'UNCONFIRMED','action':'partial','receipt':None}
    await WebCommandService().partial_close_user_trade(db_session, actor_telegram_id=ACTOR, public_ref=trade.public_ref,
        close_percent=Decimal(25), idempotency_key=KEY, lifecycle_service=life, price_service=price)
    db_session.commit()  # Simulate delivery loss after Core committed, not a stubbed success response.
    for _ in range(2):
        assert _outcome(db_session, monkeypatch, ref='TR-ACTUAL') == {'state':'CONFIRMED','action':'partial',
            'receipt':{'status':'ACTIVATED','closed_percent':25.0,'remaining_open_size_percent':75.0,'partial_close_price':110.0}}
    assert db_session.get(UserTrade, tid).open_size_percent == 75
    assert db_session.scalar(select(func.count(UserTradeEvent.id)).where(UserTradeEvent.user_trade_id == tid)) == 1
    assert db_session.scalar(select(func.count(WebCommandAudit.id))) == 1
    price.get_cached_price.assert_awaited_once()


def test_same_trade_conflict_is_distinct_and_lookup_cannot_substitute_another_actor_or_ref(db_session, accounts, monkeypatch):
    mine, other = accounts
    trade, alt, foreign = (_trade(db_session, owner, ref) for owner, ref in [(mine,'TR-MINE'),(mine,'TR-ALT'),(other,'TR-FOREIGN')])
    WebCommandService._record(db_session, idempotency_key=KEY, command_type=WebCommandService.MOVE_USER_TRADE_STOP_TO_BREAKEVEN,
        actor_user_id=mine.id,target_type='USER_TRADE',target_id=trade.id, request_hash='f'*64,
        response={'ok':True,'entity_type':'USER_TRADE','public_ref':'TR-MINE','status':'ACTIVATED','stop_loss':100.0,'id':128,'secret':'not surfaced'})
    result = _outcome(db_session,monkeypatch,ref='TR-MINE',action='breakeven')
    assert result=={'state':'CONFIRMED','action':'breakeven','receipt':{'status':'ACTIVATED','stop_loss':100.0}}
    assert _outcome(db_session,monkeypatch,ref='TR-MINE',action='close') == {'state':'CONFLICT','action':'close','receipt':None}
    assert _outcome(db_session,monkeypatch,ref=alt.public_ref,action='breakeven')['state']=='UNCONFIRMED'
    assert _outcome(db_session,monkeypatch,ref=foreign.public_ref,actor=OTHER,action='breakeven')['state']=='UNCONFIRMED'
    for ref in (foreign.public_ref,'TR-MISSING'):
        with pytest.raises(HTTPException) as err:
            _outcome(db_session,monkeypatch,ref=ref,action='breakeven')
        assert err.value.status_code==404 and err.value.detail=='Recommendation was not found'
    with pytest.raises(HTTPException) as err:
        _outcome(db_session,monkeypatch,ref='TR-MINE',actor=OTHER,route_actor=ACTOR)
    assert err.value.status_code==403


@pytest.mark.parametrize('state,result', [('PENDING', {'ok':False}), ('COMPLETED', {'ok':True,'public_ref':'TR-LOOKALIKE','entity_type':'USER_TRADE','status':'CLOSED','close_price':112})])
def test_missing_or_untrustworthy_journal_never_claims_a_refusal_or_completion(db_session, accounts, monkeypatch,state,result):
    mine, _ = accounts
    trade = _trade(db_session,mine,'TR-OWNED')
    WebCommandService._record(db_session, idempotency_key=KEY, command_type=WebCommandService.CLOSE_USER_TRADE,
        actor_user_id=mine.id,target_type='USER_TRADE',target_id=trade.id, request_hash='f'*64,response=result,status=state)
    assert _outcome(db_session,monkeypatch,ref='TR-OWNED',action='close') == {'state':'UNCONFIRMED','action':'close','receipt':None}


@pytest.mark.parametrize('action,command,safe', [
    ('close', WebCommandService.CLOSE_USER_TRADE, {'status': 'CLOSED', 'close_price': 110.0}),
    ('cancel', WebCommandService.CANCEL_USER_TRADE, {'status': 'CANCELLED'}),
    ('entry', WebCommandService.UPDATE_PENDING_USER_TRADE_ENTRY, {'status': 'WATCHLIST', 'entry': 101.0}),
    ('entry', WebCommandService.UPDATE_PENDING_USER_TRADE_ENTRY, {'status': 'PENDING_ACTIVATION', 'entry': 101.0}),
])
def test_receipt_projection_includes_only_saved_command_specific_values(db_session, accounts, monkeypatch, action, command, safe):
    mine, _ = accounts
    trade = _trade(db_session, mine, 'TR-RECEIPT')
    cancellation = {'close_price': None, 'pnl_percentage': None} if action == 'cancel' else {}
    payload = {'public_ref': trade.public_ref}
    if action == 'entry':
        payload['entry'] = '101'
    request_hash = WebCommandService._fingerprint(command, ACTOR, 'USER_TRADE', trade.id, payload)
    WebCommandService._record(db_session, idempotency_key=KEY, command_type=command,
        actor_user_id=mine.id, target_type='USER_TRADE', target_id=trade.id, request_hash=request_hash,
        response={'ok': True, 'entity_type': 'USER_TRADE', 'public_ref': trade.public_ref, 'replayed': False,
            '_meta': {'private': 77}, 'entry_from_current_trade': 322, **cancellation, **safe})
    assert _outcome(db_session, monkeypatch, ref=trade.public_ref, action=action) == {
        'state': 'CONFIRMED', 'action': action, 'receipt': safe,
    }


def test_route_uses_post_body_with_existing_service_permission_and_personal_read_gate(accounts, monkeypatch):
    app = FastAPI()
    app.include_router(webapp.router)
    client = TestClient(app)
    path = f'/api/webapp/read-models/trader/{ACTOR}/trade-command-outcome'
    headers = {'Authorization': 'Bearer fixture-key'}
    body = {'actor_telegram_id': ACTOR, 'public_ref': 'TR-NOT-FOUND', 'action': 'close', 'idempotency_key': KEY}
    assert client.post(path, json=body).status_code == 401
    assert client.get(path, headers=headers).status_code == 405
    assert client.post(path, headers=headers, json={**body, 'actor_telegram_id': OTHER}).status_code == 403
    assert client.post(path, headers=headers, json={**body, 'close_percent': 25}).status_code == 422
    missing = client.post(path, headers=headers, json=body)
    assert missing.status_code == 404 and missing.headers['cache-control'] == 'private, no-store'
    monkeypatch.setattr(webapp.settings, 'WEB_PERSONAL_READS_ENABLED', False)
    paused = client.post(path, headers=headers, json=body)
    assert paused.status_code == 503 and paused.json()['detail']['code'] == 'WEB_PERSONAL_READS_PAUSED'


@pytest.mark.asyncio
async def test_legacy_receipt_remains_replayable_and_readable(db_session, accounts, monkeypatch):
    mine, _ = accounts
    ref = 'TR-LEGACY'
    trade = _trade(db_session, mine, ref)
    command = WebCommandService.CLOSE_USER_TRADE
    fingerprint = WebCommandService._fingerprint(command, ACTOR, 'USER_TRADE', trade.id, {'public_ref': ref})
    original = {'ok': True, 'entity_type':'USER_TRADE','public_ref':ref,'status':'CLOSED','close_price':110.0,'replayed':False}
    WebCommandService._record(db_session, idempotency_key=KEY, command_type=command, actor_user_id=mine.id,
        target_type='USER_TRADE', target_id=trade.id, request_hash=fingerprint, response=original)
    db_session.commit()
    price = AsyncMock(side_effect=AssertionError('A legacy receipt must replay before any price lookup'))
    recovered = await WebCommandService().close_user_trade(db_session, actor_telegram_id=ACTOR, public_ref=ref,
        idempotency_key=KEY, lifecycle_service=None, price_service=SimpleNamespace(get_cached_price=price))
    assert recovered == original
    assert _outcome(db_session, monkeypatch, ref=ref, action='close') == {
        'state':'CONFIRMED','action':'close','receipt':{'status':'CLOSED','close_price':110.0},
    }
    price.assert_not_awaited()


@pytest.mark.parametrize('action', ['partial', 'entry'])
def test_core_rejects_a_recovery_pointer_without_required_review_terms(action):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        webapp.UserTradeOutcomeRequest(actor_telegram_id=ACTOR, public_ref='TR-OWNED',
            action=action, idempotency_key=KEY)


@pytest.mark.asyncio
@pytest.mark.parametrize('excluded', ['watch', 'plan'])
async def test_ineligible_owned_row_cannot_create_a_web_management_intent(db_session, accounts, excluded):
    from capitalguard.application.services.web_command_service import WebCommandError
    mine, _ = accounts
    trade = _trade(db_session, mine, 'TR-EXCLUDED')
    if excluded == 'watch':
        trade.tracking_kind = 'WATCH'
    else:
        trade.entry_plan_terms = {'fixture': 'withheld'}
    db_session.flush()
    prices = AsyncMock(return_value=110.0)
    lifecycle = LifecycleService(None, notifier=None)
    lifecycle._notify_trade_event = AsyncMock()
    with pytest.raises(WebCommandError, match='not found'):
        await WebCommandService().close_user_trade(db_session, actor_telegram_id=ACTOR, public_ref=trade.public_ref,
            idempotency_key=KEY, lifecycle_service=lifecycle, price_service=SimpleNamespace(get_cached_price=prices))
    assert db_session.scalar(select(func.count(WebCommandAudit.id))) == 0
    prices.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['partial', 'entry'])
async def test_subprecision_change_is_refused_before_any_effect(db_session, accounts, action):
    from capitalguard.application.services.web_command_service import WebTradeAttemptRefused
    mine, _ = accounts
    trade = _trade(db_session, mine, 'TR-TINY-CHANGE')
    if action == 'entry':
        trade.status = UserTradeStatus.WATCHLIST
    tid = trade.id
    lifecycle = LifecycleService(None, notifier=None)
    lifecycle._notify_trade_event = AsyncMock()
    svc = WebCommandService()
    common = dict(actor_telegram_id=ACTOR, public_ref=trade.public_ref, idempotency_key=KEY, lifecycle_service=lifecycle)
    with pytest.raises(WebTradeAttemptRefused):
        if action == 'partial':
            await svc.partial_close_user_trade(db_session, close_percent=Decimal('0.004'),
                price_service=SimpleNamespace(get_cached_price=AsyncMock(return_value=110.0)), **common)
        else:
            await svc.update_pending_user_trade_entry(db_session, entry=Decimal('100.000000004'), **common)
    assert db_session.get(UserTrade, tid).entry == Decimal(100)
    assert db_session.get(UserTrade, tid).open_size_percent == Decimal(100)
    assert db_session.scalar(select(func.count(UserTradeEvent.id)).where(UserTradeEvent.user_trade_id == tid)) == 0
    assert db_session.scalar(select(WebCommandAudit.status)) == 'REFUSED'
    lifecycle._notify_trade_event.assert_not_awaited()
