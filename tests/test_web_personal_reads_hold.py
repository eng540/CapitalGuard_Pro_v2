"""Personal reads: authentication first, then the persisted owner policy.

The gate is decided from the database on every request (no process
memory), a restriction keeps the owner's declared exception, and no
account data is read before that decision. Unauthenticated requests
never reach the database at all, so the owner id cannot be probed.
"""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from capitalguard.config import Settings
from capitalguard.domain.entities import UserType
from capitalguard.interfaces.api.routers import webapp

SERVICE_KEY_PATHS = [
    '/read-models/trader/40001',
    '/read-models/trader/40001/recommendations',
    '/read-models/trader/40001/recommendations/TR-fixture',
    '/read-models/trader/40001/recommendations/REC-01234567890123456789012345?paper_proof=true',
    '/read-models/private-ledger-summary?actor_telegram_id=40001',
    '/channel-following?actor_telegram_id=40001',
    '/read-models/analyst/40001/dashboard',
    '/read-models/trader/40001/historical',
    '/historical/intake?actor_telegram_id=40001',
    '/historical/intake/1?actor_telegram_id=40001',
    '/historical/intake/1/report?actor_telegram_id=40001',
]


def _client():
    app = FastAPI()
    app.include_router(webapp.router)
    return TestClient(app)


@pytest.mark.parametrize('path', SERVICE_KEY_PATHS)
def test_unauthenticated_personal_reads_never_reach_the_database(monkeypatch, path):
    monkeypatch.setattr(webapp.settings, 'API_KEY', 'isolation-key')
    lookup = Mock(side_effect=AssertionError('unauthenticated read reached the database'))
    monkeypatch.setattr(webapp, 'session_scope', lookup)
    monkeypatch.setattr(webapp, 'independent_read_session', lookup)
    with _client() as client:
        response = client.get('/api/webapp' + path)
    assert response.status_code == 401
    lookup.assert_not_called()


@pytest.mark.parametrize('path', [
    '/portfolio?initData=isolated-telegram-launch',
    '/performance?initData=isolated-telegram-launch',
    '/funnel?initData=isolated-telegram-launch',
])
def test_invalid_launch_proof_never_reaches_the_database(monkeypatch, path):
    lookup = Mock(side_effect=AssertionError('invalid proof reached the database'))
    monkeypatch.setattr(webapp, 'session_scope', lookup)
    monkeypatch.setattr(webapp, 'independent_read_session', lookup)
    monkeypatch.setattr(webapp, 'validate_telegram_data',
                        Mock(side_effect=HTTPException(status_code=403, detail='invalid')))
    with _client() as client:
        response = client.get('/api/webapp' + path)
    assert response.status_code == 403
    lookup.assert_not_called()


def test_signal_without_identity_never_reaches_the_database(monkeypatch):
    lookup = Mock(side_effect=AssertionError('anonymous signal read reached the database'))
    monkeypatch.setattr(webapp, 'session_scope', lookup)
    monkeypatch.setattr(webapp, 'independent_read_session', lookup)
    with _client() as client:
        response = client.get('/api/webapp/signal/7')
    assert response.status_code == 403
    lookup.assert_not_called()


class _GateSession:
    """Persisted policy row + user lookup, as the database would answer."""

    def __init__(self, state, user):
        self.row = SimpleNamespace(state=state, reason='اختبار قيد المالك')
        self.user = user

    def get(self, model, key, populate_existing=False):
        return self.row


def _user(user_type=UserType.TRADER, active=True):
    return SimpleNamespace(id=7, is_active=active, user_type=user_type)


def test_gate_decides_from_persisted_policy_with_owner_exception(monkeypatch):
    monkeypatch.setattr(webapp.settings, 'TELEGRAM_ADMIN_CHAT_ID', '90001')
    users = {40001: _user(), 40002: _user(UserType.ANALYST), 90001: _user()}
    monkeypatch.setattr(webapp, 'UserRepository',
                        lambda session: SimpleNamespace(
                            find_by_telegram_id=lambda telegram_id: users.get(telegram_id)))
    # Open: everyone passes, no user lookup needed.
    webapp.require_web_personal_reads(_GateSession('open', None), 40001)
    # Restricted: trader and analyst paused with the declared reason,
    # the owner keeps reading (declared exception).
    for telegram_id in (40001, 40002):
        with pytest.raises(HTTPException) as refused:
            webapp.require_web_personal_reads(_GateSession('restricted', None), telegram_id)
        assert refused.value.status_code == 503
        assert refused.value.detail['code'] == 'WEB_PERSONAL_READS_PAUSED'
        assert 'اختبار قيد المالك' in refused.value.detail['message']
        assert refused.value.headers['Cache-Control'] == 'private, no-store'
    webapp.require_web_personal_reads(_GateSession('restricted', None), 90001)
    # Paused: nobody, owner included. Owner id without an active row: no.
    with pytest.raises(HTTPException):
        webapp.require_web_personal_reads(_GateSession('paused', None), 90001)
    users[90001] = _user(active=False)
    with pytest.raises(HTTPException):
        webapp.require_web_personal_reads(_GateSession('restricted', None), 90001)


def test_restricted_policy_pauses_authenticated_trader_before_data_read(monkeypatch):
    monkeypatch.setattr(webapp.settings, 'API_KEY', 'isolation-key')
    monkeypatch.setattr(webapp.settings, 'TELEGRAM_ADMIN_CHAT_ID', '90001')
    session = _GateSession('restricted', _user())
    monkeypatch.setattr(webapp, 'independent_read_session', lambda: nullcontext(session))
    monkeypatch.setattr(webapp, 'UserRepository',
                        lambda s: SimpleNamespace(find_by_telegram_id=lambda telegram_id: _user()))
    data_read = Mock(side_effect=AssertionError('personal data read past the gate'))
    monkeypatch.setattr(webapp, 'list_channel_following', data_read)
    with _client() as client:
        response = client.get('/api/webapp/channel-following?actor_telegram_id=40001',
                              headers={'Authorization': 'Bearer isolation-key'})
    assert response.status_code == 503
    assert response.json()['detail']['code'] == 'WEB_PERSONAL_READS_PAUSED'
    data_read.assert_not_called()


def test_personal_reads_open_by_default_despite_legacy_env_and_catalog_works(monkeypatch):
    monkeypatch.delenv('WEB_PERSONAL_READS_ENABLED', raising=False)
    assert Settings(_env_file=None).WEB_PERSONAL_READS_ENABLED is False  # legacy env no longer gates
    webapp.require_web_personal_reads(_GateSession('open', None), 40001)  # must not raise
    monkeypatch.setattr(webapp.settings, 'API_KEY', 'isolation-key')
    with _client() as client:
        response = client.get('/api/webapp/recommendations/assets?market=Spot',
                              headers={'Authorization': 'Bearer isolation-key'})
    assert response.status_code == 200
    assert response.json()['ok'] is True


def test_historical_outcome_requires_service_key_before_database(monkeypatch):
    monkeypatch.setattr(webapp.settings, 'API_KEY', 'isolation-key')
    lookup = Mock(side_effect=AssertionError('unauthenticated outcome reached the database'))
    monkeypatch.setattr(webapp, 'independent_read_session', lookup)
    with _client() as client:
        response = client.post('/api/webapp/historical/intake/outcome', json={
            'actor_telegram_id': 40001, 'operation_key': '40000000-0000-4000-8000-000000000001',
        })
    assert response.status_code == 401
    lookup.assert_not_called()
