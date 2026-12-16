"""The existing Core detail route serves only the configured analyst's own paper evidence."""
import asyncio

from fastapi import FastAPI
from fastapi.testclient import TestClient

from capitalguard.application.services.audit_service import AuditService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import Recommendation, User
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from capitalguard.interfaces.api.routers import webapp
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401
from tests.test_pg_native_spot_sequence import _point
from tests.test_pg_stage_b_native_evaluator import _accept

_ANALYST = 3696045
_WRONG = 3696046
_KEY = {'Authorization': 'Bearer local-test-service-key'}


def _path(telegram_id, public_ref):
    return f'/api/webapp/read-models/trader/{telegram_id}/recommendations/{public_ref}'


def _setup(factory, monkeypatch):
    monkeypatch.setattr(webapp.settings, 'API_KEY', 'local-test-service-key')
    monkeypatch.setattr(webapp.settings, 'NATIVE_SPOT_PAPER_ANALYST_TELEGRAM_ID', _ANALYST)
    monkeypatch.setattr(webapp, 'independent_read_session', factory)
    monkeypatch.setattr(webapp, 'session_scope', factory)
    app = FastAPI()
    app.include_router(webapp.router)
    repo = RecommendationRepository()
    app.state.services = {'audit_service': AuditService(repo, UserRepository)}
    rid = _accept(factory, paper=True, targets=[
        {'price': '120', 'close_percent': 50}, {'price': '140', 'close_percent': 50},
    ])
    with factory.begin() as session:
        rec = session.get(Recommendation, rid)
        rec.analyst.is_active = True
        session.add(User(telegram_user_id=_WRONG, user_type=UserType.ANALYST, is_active=True))
        ref = rec.public_ref
        revision = rec.native_acceptance_revision
    return TestClient(app), rid, ref, revision, repo


def test_existing_detail_paper_proof_reads_durable_ordered_effects(factory, monkeypatch):
    client, rid, ref, revision, repo = _setup(factory, monkeypatch)
    path = _path(_ANALYST, ref)
    assert client.get(path, headers=_KEY).status_code == 404  # unchanged UserTrade view

    def read():
        response = client.get(path, headers=_KEY, params={'paper_proof': 'true'})
        assert response.status_code == 200, response.text
        assert response.headers['cache-control'] == 'no-store'
        return response.json()

    before = read()
    assert before['paper_proof'] == {'stage': 'NO_FENCE'}
    assert [event['event_type'] for event in before['events']] == ['CREATED_PENDING']
    assert before['events'][0]['event_timestamp'].endswith('+00:00')

    dispatcher = NativeSpotSequenceDispatch(LifecycleService(repo, None), factory, factory.begin, paper_analyst=_ANALYST)
    fence = _point(10, '96')
    assert dispatcher.bind_acceptance_only(((rid, revision),), fence) == [(rid, revision)]
    assert read()['paper_proof'] == {'stage': 'FENCE_ONLY', 'fence': 10}

    def drive(*page):
        asyncio.run(dispatcher.apply(dispatcher.snapshot(), page))

    prefix = (fence, _point(11, '99'), _point(12, '101'), _point(13, '110'))
    for _ in range(3):
        drive(*prefix)
    activated = read()
    assert activated['events'][1]['event_type'] == 'ACTIVATED'
    assert activated['paper_proof']['first'] == 11
    assert activated['paper_proof']['activation_sequence'] == 12
    for _ in range(2):
        drive(_point(14, '119'), _point(15, '121'))
    assert float(read()['open_size_percent']) == 50
    for _ in range(2):
        drive(_point(16, '89'))
    done = read()
    assert done == read()  # no writes, replay remains one effect each
    assert done['public_ref'] == ref and float(done['open_size_percent']) == 0
    events = done['events']
    assert [event['event_type'] for event in events] == ['CREATED_PENDING', 'ACTIVATED', 'TP1_HIT', 'PARTIAL', 'FINAL_CLOSE']
    assert [event['sequence'] for event in events[1:]] == [12, 15, 15, 16]
    assert [float(event['contract_price']) for event in events[1:]] == [100, 120, 120, 90]
    assert float(events[3]['original_close_percent']) == 50
    assert float(events[4]['remaining_close_percent']) == 50
    assert events[4]['reason'] == 'SL_HIT' and events[4]['result_basis'] == 'WEIGHTED_EXITS'
    assert all(event['event_timestamp'].endswith('+00:00') for event in events)
    assert revision not in str(done) and 'id' not in done
    assert done['status'] == 'CLOSED'
    assert done['committed_lifecycle'] == {'latest_event': 'FINAL_CLOSE', 'event_count': 5}
    assert done['paper_proof']['stage'] == 'ACTIVATION_PROVED'
    assert 'unavailable_reason' not in done['paper_proof']
    with factory.begin() as session:
        rec = session.get(Recommendation, rid)
        progress = dict(rec.native_entry_progress)
        receipt = progress.pop('spot_activation_receipt')
        rec.native_entry_progress = progress
    historical = read()
    assert historical['status'] == 'CLOSED'
    assert historical['committed_lifecycle'] == done['committed_lifecycle']
    assert historical['events'] == events
    assert historical['paper_proof'] == {
        'stage': 'UNAVAILABLE',
        'unavailable_reason': 'ORIGINAL_ACTIVATION_RECEIPT_MISSING_AFTER_EXIT',
    }
    assert 'spot_activation_receipt' not in str(historical)
    with factory.begin() as session:
        rec = session.get(Recommendation, rid)
        assert rec.native_entry_progress == progress  # the HTTP read never backfills
        rec.native_entry_progress = {**progress, 'spot_activation_receipt': {**receipt, 'checkpoint': None}}
    invalid = read()
    assert invalid['committed_lifecycle'] == done['committed_lifecycle']
    assert invalid['paper_proof'] == {
        'stage': 'UNAVAILABLE',
        'unavailable_reason': 'ORIGINAL_ACTIVATION_EVIDENCE_NOT_VERIFIED',
    }


def test_existing_detail_paper_proof_refuses_missing_key_invalid_key_and_cross_owner(factory, monkeypatch):
    client, rid, ref, _, _ = _setup(factory, monkeypatch)
    path = _path(_ANALYST, ref)
    params = {'paper_proof': 'true'}
    with monkeypatch.context() as mp:
        def forbidden():
            raise AssertionError('Unauthenticated requests cannot open a DB session')
        mp.setattr(webapp, 'independent_read_session', forbidden)
        assert client.get(path, params=params).status_code == 401
        assert client.get(path, headers={'Authorization': 'Bearer wrong'}, params=params).status_code == 403
        mp.setattr(webapp.settings, 'API_KEY', None)
        response = client.get(path, headers=_KEY, params=params)
        assert response.status_code == 503
        assert response.json() == {'detail': 'Core service API key is not configured'}

    def fetch(actor, token):
        return client.get(_path(actor, token), headers=_KEY, params=params)

    absent = fetch(_ANALYST, 'REC-' + '0' * 26)
    assert absent.status_code == 404
    for actor, token in ((_WRONG, ref), (_ANALYST, str(rid))):
        denied = fetch(actor, token)
        assert denied.status_code == 404 and denied.json() == absent.json()
    with factory.begin() as session:
        row = session.get(Recommendation, rid)
        row.analyst = UserRepository(session).find_by_telegram_id(_WRONG)
    assert fetch(_ANALYST, ref).json() == absent.json()  # right actor, foreign row
    monkeypatch.setattr(webapp.settings, 'NATIVE_SPOT_PAPER_ANALYST_TELEGRAM_ID', _WRONG)
    with factory.begin() as session:
        session.get(Recommendation, rid).analyst.is_active = False
    assert fetch(_WRONG, ref).json() == absent.json()  # correct owner but inactive
    with factory.begin() as session:
        row = session.get(Recommendation, rid)
        row.analyst.is_active = True
        row.native_acceptance_revision = None
    assert fetch(_WRONG, ref).json() == absent.json()  # no non-paper projection
