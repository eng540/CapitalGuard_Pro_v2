import json
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from inspect import unwrap

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from capitalguard.application.services import closed_results_archive as archive
from capitalguard.domain.entities import RecommendationStatus, UserTradeStatus, UserType
from capitalguard.infrastructure.db.models import UserTrade
from capitalguard.interfaces.api.routers import webapp
from tests.test_stage_e_private_export import _rec, _user

AT = datetime(2026, 12, 19, 5, tzinfo=timezone.utc)
ACTOR = 810021
OTHER = 810022


def _request(*proof, key='fixture-key'):
    h = [(b'authorization', f'Bearer {key}'.encode())] if key else []
    h.extend((b'x-capitalguard-archive-actor', str(actor).encode()) for actor in proof)
    return Request({'type': 'http', 'headers': h})


@pytest.fixture
def accounts(db_session, monkeypatch):
    monkeypatch.setattr(webapp.settings, 'API_KEY', 'fixture-key')
    monkeypatch.setattr(webapp.settings, 'WEB_PERSONAL_READS_ENABLED', True)
    monkeypatch.setattr(webapp, 'independent_read_session', lambda: nullcontext(db_session))
    return _user(db_session, ACTOR, UserType.ANALYST), _user(db_session, OTHER, UserType.TRADER)


def _trade(db, user, ref, *, value=None, basis=None, status=UserTradeStatus.CLOSED, end=AT, active=AT, tag=None):
    db.add(UserTrade(user_id=user.id, public_ref=ref, tracking_kind=tag, asset='BTCUSDT', market='Spot', side='LONG',
                     entry=Decimal(100), stop_loss=Decimal(90), targets=[], status=status, closed_at=end,
                     activated_at=active, pnl_percentage=None if value is None else Decimal(value), pnl_basis=basis))


def _read(actor, *proof):
    return unwrap(webapp.get_closed_results_archive)(str(actor), _request(*proof))


def test_two_accounts_two_scopes_exact_basis_times_and_real_zero(db_session, accounts):
    mine, other = accounts
    _trade(db_session, mine, 'PERSONAL-LEGACY', value='-3')
    _trade(db_session, mine, 'PERSONAL-ZERO', value='0', basis='WEIGHTED_EXITS', end=AT + timedelta(minutes=1))
    _trade(db_session, mine, 'PERSONAL-UNCERTAIN', value='1.50', basis='EXITS_INCOMPLETE')
    _trade(db_session, mine, None, value='40', active=None, end=None)
    _trade(db_session, mine, 'OPEN', status=UserTradeStatus.ACTIVATED)
    _trade(db_session, mine, 'CANCELLED', status=UserTradeStatus.CANCELLED)
    _trade(db_session, mine, 'WATCH', tag='WATCH')
    _trade(db_session, other, 'PERSONAL-OTHER', value='50')
    own_rec = _rec(db_session, mine.id, RecommendationStatus.CLOSED, exit_price=Decimal('110'),
                   events=('ACTIVATED', 'FINAL_CLOSE'))
    own_rec.public_ref, own_rec.closed_at = 'OWN-REC', AT
    _rec(db_session, mine.id, RecommendationStatus.CLOSED, asset='NO-ACTIVATION')
    _rec(db_session, mine.id, RecommendationStatus.ACTIVE, asset='NOT-CLOSED')
    _rec(db_session, other.id, RecommendationStatus.CLOSED, asset='OTHER-PRIVATE-REC')
    db_session.flush()

    response = _read(ACTOR, ACTOR)
    assert response.headers['cache-control'] == 'private, no-store'
    body = json.loads(response.body)
    assert body['coverage'] == {'order':'CLOSED_DESC_UNTIMED_LAST', 'limit_per_scope':40}
    assert datetime.fromisoformat(body['as_of']).tzinfo == timezone.utc
    personal, owned = body['reports']
    assert personal['scope'] == 'PERSONAL_CLOSED_TRADES'
    assert personal['closed_count'] == 4 and personal['denominator'] == 3
    assert personal['basis_mix'] == {'WEIGHTED_EXITS':1,'LEGACY_LAST_EXIT':1,'EXITS_INCOMPLETE':1}
    rows = personal['items']
    assert [r['public_ref'] for r in rows] == ['PERSONAL-ZERO','PERSONAL-UNCERTAIN','PERSONAL-LEGACY',None]
    assert [r['coverage'] for r in rows] == ['WEIGHTED_COMPLETE','EXITS_INCOMPLETE','LAST_EXIT_ONLY','NO_RESULT']
    assert Decimal(rows[0]['value']) == Decimal(0) and rows[0]['closed_at'] == (AT + timedelta(minutes=1)).isoformat()
    assert Decimal(rows[1]['value']) == Decimal('1.50')
    assert rows[-1]['value'] is None and rows[-1]['closed_at'] is None and rows[-1]['detail_ref'] is None
    assert rows[-1]['reason'] == 'NOT_ACTIVATED'
    assert rows[0]['detail_ref'] == 'PERSONAL-ZERO'
    assert owned['scope'] == 'OWN_ANALYST_CLOSED_RECOMMENDATIONS'
    assert owned['closed_count'] == 2 and owned['denominator'] == 1
    assert Decimal(owned['items'][0]['value']) == Decimal(10)
    assert owned['items'][0]['basis'] == 'LEGACY_LAST_EXIT' and owned['items'][0]['detail_ref'] is None
    assert owned['items'][1]['reason'] == 'EXPIRED_BEFORE_ENTRY'
    assert set(rows[0]) == {'public_ref','detail_ref','asset','market','closed_at','value','basis','coverage','reason'}
    assert all(word not in response.body.decode() for word in ['PERSONAL-OTHER','OTHER-PRIVATE-REC','NOT-CLOSED'])
    person_b = json.loads(_read(OTHER, OTHER).body)['reports']
    assert [r['scope'] for r in person_b] == ['PERSONAL_CLOSED_TRADES']
    assert [r['public_ref'] for r in person_b[0]['items']] == ['PERSONAL-OTHER']


def test_window_denominator_excludes_older_measured_rows_and_empty_window_is_not_all(db_session, accounts, monkeypatch):
    mine, _ = accounts
    monkeypatch.setattr(archive,'ARCHIVE_LIMIT',2)
    _trade(db_session, mine, 'OLDER', value='19', end=AT - timedelta(days=5))
    _trade(db_session, mine, 'NEWER', value='12')
    _trade(db_session, mine, 'NEWEST', value=None, end=AT+timedelta(minutes=2))
    db_session.flush()
    scope = json.loads(_read(ACTOR, ACTOR).body)['reports'][0]
    assert [i['public_ref'] for i in scope['items']] == ['NEWEST','NEWER']
    assert scope['closed_count'] == 2 and scope['denominator'] == 1 and scope['has_more'] is True
    assert json.loads(_read(OTHER, OTHER).body)['reports'][0]['denominator'] == 0


@pytest.mark.parametrize('path,proof', [(ACTOR,()), (ACTOR,(OTHER,)), (ACTOR,(ACTOR,ACTOR)), ('bad',(ACTOR,)), (819999,(819999,))])
def test_missing_mismatched_duplicate_or_unknown_identity_refused(accounts, path, proof):
    with pytest.raises(HTTPException) as denied:
        _read(path, *proof)
    assert denied.value.status_code == 403
    assert denied.value.detail['code'] == 'CLOSED_RESULTS_ACTOR_REQUIRED'
    assert 'هوية' in denied.value.detail['message']


def test_actual_get_and_existing_core_flag_and_key(accounts, monkeypatch):
    app = FastAPI()
    app.include_router(webapp.router)
    client = TestClient(app)
    path = f'/api/webapp/read-models/trader/{ACTOR}/closed-results'
    headers = {'Authorization':'Bearer fixture-key','X-CapitalGuard-Archive-Actor':str(ACTOR)}
    assert client.get(path, headers={'X-CapitalGuard-Archive-Actor':str(ACTOR)}).status_code == 401
    assert client.get(path, headers={'Authorization':'Bearer fixture-key'}, params={'actor':ACTOR}).status_code == 403
    assert client.get(path, headers=headers).json()['reports'][0]['items'] == []
    monkeypatch.setattr(webapp.settings,'WEB_PERSONAL_READS_ENABLED',False)
    paused = client.get(path,headers=headers)
    assert paused.status_code == 503 and paused.json()['detail']['code'] == 'WEB_PERSONAL_READS_PAUSED'
